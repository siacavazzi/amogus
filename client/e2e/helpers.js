const { expect, devices } = require('@playwright/test');

const BETA = process.env.E2E_BETA === '1';
const PHONE = {
    userAgent: devices['iPhone 13'].userAgent,
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 2,
    isMobile: true,
    hasTouch: true,
};
const DESKTOP = { viewport: { width: 1440, height: 900 } };
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
// The release id in src/whatsNew.js: phones that have "seen" it skip the "what's new" pop-up.
const WHATS_NEW_ID = (/\bid: '([^']+)'/.exec(require('fs').readFileSync(require('path').join(__dirname, '../src/whatsNew.js'), 'utf8')) || [])[1];
// Hold "see your role" on every phone; returns the phones that turned out to be intruders.
async function revealAllRoles(phones) {
    const intruders = [];
    for (const phone of phones) {
        const release = await hold(phone, phone.getByText('Hold to see it').first(), 500);
        if (/Intruder/.test(await phone.locator('body').innerText())) intruders.push(phone);
        await release();
        await tapGotIt(phone);
    }
    return intruders;
}

// Whether something shows up within a short wait (for screens that only some flows show).
const appears = (locator, timeout = 3000) => locator.first().waitFor({ state: 'visible', timeout }).then(() => true, () => false);

// A fresh browser per person, marked as test traffic (and on beta, when testing beta).
const openContexts = new Set();

async function openPage(browser, name, { feedbackPrompt = false, whatsNew = false, ...options } = {}) {
    const context = await browser.newContext(options);
    openContexts.add(context);
    // Runs in every document, including the blank page a new tab starts on, where storage is off.
    await context.addInitScript(() => { try { localStorage.setItem('sus_e2e', '1'); } catch (_) { /* about:blank */ } });
    // The "How was this game?" prompt covers the result screen after 20 s. Tests that aren't about it
    // start snoozed, the way "Don't ask again" leaves a phone, so their taps on Play Again aren't blocked.
    if (!feedbackPrompt) {
        await context.addInitScript(() => {
            try { localStorage.setItem('sus_party_feedback_snoozed_until', String(Date.now() + 365 * 24 * 3600 * 1000)); } catch (_) { /* about:blank */ }
        });
    }
    // Likewise "what's new": tests that aren't about it start on a phone that has already read it.
    if (!whatsNew && WHATS_NEW_ID) {
        await context.addInitScript(id => {
            try { if (!localStorage.getItem('sus_whats_new_v1')) localStorage.setItem('sus_whats_new_v1', JSON.stringify({ seen: id })); } catch (_) { /* about:blank */ }
        }, WHATS_NEW_ID);
    }
    if (BETA) {
        const { hostname } = new URL(process.env.E2E_BASE_URL);
        await context.addCookies([{ name: 'sus_channel', value: 'beta', domain: hostname, path: '/' }]);
    }
    // Safari's endlessly looping decorations (the shine on the crew's bar, the glowing intruder count,
    // the reactor's moving stripes) play once and stop. Playwright's WebKit on the CI machines has no
    // graphics card, so every page repaints each loop on the CPU: eleven phones and a big screen kept
    // a 4-core machine at a load of about 30, games took three times as long, and pages stalled long
    // enough for clicks to hang and sockets to drop. Animations that play once still play in full.
    if (isWebKit(context)) {
        await context.addInitScript(() => {
            const stopLoops = () => {
                const style = document.createElement('style');
                style.textContent = '*, *::before, *::after { animation-iteration-count: 1 !important; }';
                document.documentElement.appendChild(style);
            };
            if (document.documentElement) stopLoops(); else document.addEventListener('DOMContentLoaded', stopLoops);
        });
    }
    const page = await context.newPage();
    await routeSocket(page);
    page.person = name;
    page.errors = [];
    page.on('pageerror', error => {
        page.errors.push(error.message);
        // The stack says where it broke, which the message alone doesn't (Safari's especially).
        console.log(`[${name}] page error: ${error.stack || error.message}`);
    });
    // Confirm prompts ("Did the intruder get you?") get a yes, as the person meant to tap it.
    page.on('dialog', dialog => dialog.accept());
    return page;
}

const openPhone = (browser, name, extra = {}) => openPage(browser, name, { ...PHONE, ...extra });
const openReactor = (browser, extra = {}) => openPage(browser, 'Reactor', { ...DESKTOP, ...extra });
const openPhones = (browser, names, extra = {}) => Promise.all(names.map(name => openPhone(browser, name, extra)));

async function skipTutorialPrompt(page) {
    const skip = page.getByRole('button', { name: 'Skip for now' });
    // It can close by itself (an invite link joins straight away), so a missed tap is fine.
    if (await appears(skip, 4000)) await skip.click({ timeout: 2000 }).catch(() => {});
}

// Pick the example task list, apply any settings, and open the room.
//   settings: { intruders, meltdownTime, tasksPerPlayer, startingCards, cardDrawChance,
//               deck: { 'EMP': 1, 'Fake Task': 1, ... } (a custom deck; unnamed cards are set to 0),
//               groupTasks: true (no list; the room writes its tasks together in the lobby),
//               meetingQuorum: false (big games wait for everyone to slide ready, not 80%),
//               lateJoin: false (latecomers wait for the next round instead of joining the round) }
// Adds the example list and waits for it to land in "Your saved lists". That list refreshes a
// moment after the add and pushes "Use This Task List" down the page; a tap in that moment
// (Safari, on the live beta) went down on the button and came up beside it, so nothing happened.
async function addExampleList(page) {
    await page.getByText('Add Example List').first().click();
    await expect(page.locator('.hs-listrow__meta').first()).toHaveText(/\d+ tasks · [A-Z0-9]{6}/);
}

// Reads the code of a list in "Your saved lists".
async function savedListCode(page, name) {
    const meta = page.locator('.hs-listrow', { hasText: name }).first().locator('.hs-listrow__meta');
    await expect(meta).toHaveText(/\d+ tasks · [A-Z0-9]{6}/);
    return (await meta.textContent()).split('·').pop().trim();
}

// Create New Game. A laptop first says everyone plays on a phone; carry on setting up there.
async function tapCreateNewGame(page) {
    await page.getByText('Create New Game').first().click();
    const setUpHere = page.getByRole('button', { name: /Set up on this laptop/ });
    const taskList = page.getByRole('heading', { name: 'Task list' });
    await expect(setUpHere.or(taskList)).toBeVisible();
    if (await setUpHere.isVisible()) await setUpHere.click();
}

async function setUpRoom(page, settings = {}) {
    await page.goto('/play');
    await skipTutorialPrompt(page);
    await tapCreateNewGame(page);
    if (settings.groupTasks) {
        await page.getByRole('button', { name: /Create Tasks with Group/ }).click();
    } else {
        await addExampleList(page);
        await page.getByText('Use This Task List').first().click();
    }
    await expect(page.getByRole('heading', { name: 'Game settings' })).toBeVisible();
    // Rooms start on Auto (1 intruder per 5 players). A number picks it; past 4 it uses the stepper.
    if (settings.intruders === 'auto') {
        await page.getByRole('button', { name: 'Auto', exact: true }).click();
    } else if (settings.intruders) {
        const pick = Math.min(settings.intruders, 4);
        await page.getByRole('group', { name: 'Number of Intruders' }).getByRole('button', { name: String(pick), exact: true }).click();
        for (let n = pick; n < settings.intruders; n++) await page.getByRole('button', { name: 'Increase Intruders' }).click();
    }
    const sliders = {
        meltdownTime: 'setting-meltdown-time',
        tasksPerPlayer: 'setting-tasks-per-player',
        startingCards: 'setting-starting-cards',
        cardDrawChance: 'setting-card-draw-chance',
    };
    const wanted = Object.keys(sliders).filter(key => settings[key] !== undefined);
    if (wanted.length || settings.deck || settings.meetingQuorum === false || settings.lateJoin === false) {
        await page.getByRole('button', { name: /Advanced Settings/ }).click();
        // The task goal starts on Auto, which hides its slider; a number turns Auto off.
        if (settings.tasksPerPlayer !== undefined) {
            const autoTasks = page.getByRole('button', { name: 'Auto task goal' });
            if (await autoTasks.getAttribute('aria-pressed') === 'true') await autoTasks.click();
        }
        for (const key of wanted) await page.locator(`#${sliders[key]}`).fill(String(settings[key]));
    }
    if (settings.meetingQuorum === false) {
        await page.getByRole('button', { name: /^Everyone ready/ }).click();
        await expect(page.getByRole('button', { name: /^Everyone ready/ })).toHaveAttribute('aria-pressed', 'true');
    }
    if (settings.lateJoin === false) {
        await page.getByRole('button', { name: /^Wait for next round/ }).click();
        await expect(page.getByRole('button', { name: /^Wait for next round/ })).toHaveAttribute('aria-pressed', 'true');
    }
    if (settings.deck) {
        await page.getByRole('button', { name: /^Custom/ }).click();
        for (const stepper of await page.locator('.hs-stepper').all()) {
            const label = (await stepper.locator('b').textContent()).trim();
            const target = settings.deck[label] || 0;
            const value = stepper.locator('.hs-stepper__val');
            for (let i = 0; i < 40 && Number(await value.textContent()) !== target; i++) {
                const step = Number(await value.textContent()) > target ? 'Decrease' : 'Increase';
                await stepper.getByRole('button', { name: `${step} ${label}` }).click();
            }
            await expect(value).toHaveText(String(target));
        }
    }
    await page.getByText('Open Room').first().click();
}

// The reactor creates the room; returns the room code.
async function createRoom(page, settings) {
    await setUpRoom(page, settings);
    const code = page.getByTestId('room-code');
    await expect(code).toHaveText(/^[A-Z]{4}$/);
    return (await code.textContent()).trim();
}

// A phone that creates the room goes straight on to pick a name; returns the room code.
async function createRoomOnPhone(page, settings) {
    await setUpRoom(page, settings);
    await expect(page.getByPlaceholder(/name/i).first()).toBeVisible();
    return page.evaluate(() => localStorage.getItem('room_code'));
}

// A phone hosts a room and everyone joins; the reactor too, when there is one.
async function gatherRoom({ host, phones, reactor, settings }) {
    const code = await createRoomOnPhone(host, settings);
    await enterName(host);
    if (reactor) await connectReactor(reactor, code);
    for (const phone of phones) if (phone !== host) await joinRoom(phone, code);
    return code;
}

// The reactor joins an existing room from its invite link.
async function connectReactor(page, code) {
    await page.goto(`/play?room=${code}`);
    // The link joins by itself; tap Join Game only if it is still waiting for one.
    if (!(await appears(page.getByTestId('room-code'), 5000))) await page.getByRole('button', { name: /Join Game/ }).click();
    await expect(page.getByTestId('room-code')).toHaveText(code);
}

async function joinRoom(page, code) {
    await page.goto(`/play?room=${code}`);
    await skipTutorialPrompt(page);
    // An invite link fills the code in; some builds still ask to confirm it.
    if (!(await appears(page.getByPlaceholder(/name/i), 5000))) await page.getByRole('button', { name: /Join Game/ }).click();
    await enterName(page);
}

// After the name the selfie camera comes first; this takes the avatar route instead. Phones
// with no camera (Playwright's WebKit) land on the avatars by themselves. `say` translates.
async function nextToAvatars(page, say = text => text) {
    await page.getByText(say('Next: Take a selfie')).click();
    const join = page.getByRole('button', { name: say('Join Game'), exact: true });
    const avatars = page.getByText(say('Pick an avatar instead'), { exact: true });
    await expect(join.or(avatars)).toBeVisible();
    if (!(await join.isVisible())) await avatars.click({ timeout: 3000 }).catch(() => {});
    await expect(join).toBeVisible();
}

async function enterName(page) {
    await page.getByPlaceholder(/name/i).first().fill(page.person);
    await nextToAvatars(page);
    await page.getByRole('button', { name: 'Join Game', exact: true }).click();
    await expect(page.getByText('You', { exact: true })).toBeVisible();
}

// Press and hold an element for a while, as a finger would.
async function hold(page, locator, ms) {
    const box = await locator.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await sleep(ms);
    return async () => page.mouse.up();
}

// Tap a button that asks "Are you sure?" (window.confirm). In Playwright's WebKit a real tap that
// opens a confirm never returns, and a tap sent from the page doesn't get the dialog handler's yes
// either, so there the page's confirm says yes for that one tap. Safari on a phone shows the dialog.
async function tapAndConfirm(locator) {
    if (!isWebKit(locator.page())) return locator.click();
    await expect(locator).toBeVisible();
    await locator.evaluate(button => {
        const ask = window.confirm;
        window.confirm = () => true;
        try { button.click(); } finally { window.confirm = ask; }
    });
}

// A person can tap it where it is now: on screen without scrolling, and nothing drawn on top of it.
// Playwright's own click scrolls the page and only waits for the cover to move, so a button hidden
// under the ready slider passed every test while nobody in a real room could reach it.
async function expectTappable(locator, message) {
    await expect(locator, message).toBeVisible();
    const verdict = await locator.evaluate(element => {
        const box = element.getBoundingClientRect();
        const inView = box.top >= 0 && box.left >= 0 && box.bottom <= window.innerHeight && box.right <= window.innerWidth;
        const points = [[0.5, 0.5], [0.15, 0.5], [0.85, 0.5], [0.5, 0.2], [0.5, 0.8]];
        const covered = points.map(([x, y]) => document.elementFromPoint(box.left + box.width * x, box.top + box.height * y))
            .filter(hit => !hit || !(hit === element || element.contains(hit)))
            .map(hit => (hit ? `${hit.tagName.toLowerCase()}.${String(hit.className).slice(0, 40)}` : 'nothing'));
        return { inView, covered, box: [Math.round(box.top), Math.round(box.bottom), window.innerHeight] };
    });
    expect(verdict.inView, `${message || 'element'} is off screen ${JSON.stringify(verdict.box)}`).toBe(true);
    expect(verdict.covered, `${message || 'element'} is covered`).toEqual([]);
}

// Takes a page or a browser context.
const isWebKit = target => (target.context ? target.context() : target).browser().browserType().name() === 'webkit';

// The big screen's SABOTAGE CORE. Often the screen's first tap since it loaded, and in Playwright's
// WebKit that tap can go through but never be acknowledged, so click() hangs (see tapGotIt). There
// it is sent from the page.
async function tapSabotage(reactor) {
    const button = reactor.getByRole('button', { name: /SABOTAGE CORE/ });
    if (!isWebKit(reactor)) return button.click();
    await expect(button).toBeEnabled();
    await button.evaluate(element => element.click());
}

// Close the role pop-up. In Playwright's WebKit, a phone whose first tap since loading the page is
// this one (a latecomer who reloaded) never gets the tap acknowledged: the pop-up closes and the
// page carries on, but click() waits forever. There the tap is sent from the page instead, and
// the pop-up closing is what's checked.
async function tapGotIt(phone) {
    const button = phone.getByText('Got it');
    if (!isWebKit(phone)) return button.click();
    await expect(button).toBeVisible();
    await button.evaluate(element => element.click());
    await expect(phone.getByText('Hold to see it')).toHaveCount(0);
}

// The game's socket goes through Playwright, so goOffline cuts it at once, as a phone losing its
// connection does. setOffline alone doesn't: Playwright's WebKit keeps an open WebSocket working,
// and Chromium sometimes keeps it until the ping timeout (on localhost especially), which hid
// what the app does when the drop is noticed straight away.
async function routeSocket(page) {
    page.sockets = [];
    await page.routeWebSocket(/socket\.io/, ws => {
        if (page.offline) return ws.close({ code: 1006, reason: 'offline' });
        page.sockets.push(ws);
        ws.connectToServer();
    });
}

// Cut a page off the network (and its game socket with it), or bring it back.
async function goOffline(page) {
    page.offline = true;
    await page.context().setOffline(true);
    for (const ws of page.sockets.splice(0)) await ws.close({ code: 1006, reason: 'offline' }).catch(() => {});
}

async function goOnline(page) {
    page.offline = false;
    await page.context().setOffline(false);
}

// Lock a phone the way an iPhone does in a pocket: the page goes hidden, its JavaScript stops,
// and its connection drops. Returns unlock(), which brings it back in the same order a phone does.
// Chromium only: it pauses the page's JavaScript through the DevTools protocol. (Chromium's own
// "frozen" page state breaks localStorage after it resumes, which phones don't do.)
async function lock(page) {
    const cdp = await page.context().newCDPSession(page);
    const setVisible = visible => page.evaluate(shown => {
        Object.defineProperty(document, 'visibilityState', { value: shown ? 'visible' : 'hidden', configurable: true });
        Object.defineProperty(document, 'hidden', { value: !shown, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    }, visible);
    await setVisible(false);
    await goOffline(page);
    await cdp.send('Debugger.enable');
    await cdp.send('Debugger.pause');
    return async () => {
        await goOnline(page);
        await cdp.send('Debugger.resume');
        await cdp.send('Debugger.disable').catch(() => {});
        // The connecting screen's reload timer ran out while the phone was locked, so it can
        // reload the page the moment it wakes, as an iPhone does. A fresh page is visible anyway.
        await setVisible(true).catch(error => {
            if (!/context was destroyed|navigat/i.test(error.message)) throw error;
        });
        await cdp.detach().catch(() => {});
    };
}

// Every phone peeks at its role; returns the intruder's page.
async function revealRoles(phones) {
    let intruder;
    for (const phone of phones) {
        const release = await hold(phone, phone.getByText('Hold to see it').first(), 500);
        const role = await phone.locator('body').innerText();
        if (/Intruder/.test(role)) intruder = phone;
        await release();
        await tapGotIt(phone);
    }
    expect(intruder, 'one phone is the intruder').toBeTruthy();
    return intruder;
}

// Swipe a slider all the way across (finishing a task, or readying up for a meeting).
// On the round screen a crewmate taps a task first, so tap the current one if none is picked.
async function swipe(page) {
    // A phone that took its seat back (Play here) shows the role pop-up again: close it first.
    const peek = page.getByText('Hold to see it').first();
    if (await peek.isVisible().catch(() => false)) {
        const release = await hold(page, peek, 500);
        await release();
        await tapGotIt(page);
    }
    const hand = page.getByTestId('task-hand');
    if (await hand.isVisible().catch(() => false) && await hand.locator('[aria-pressed="true"]').count() === 0) {
        const current = page.getByTestId('current-task').first();
        if (await current.isVisible().catch(() => false)) await current.click();
    }
    const handle = page.getByRole('slider').first();
    await expect(handle).toBeVisible();
    const box = await handle.boundingBox();
    const y = box.y + box.height / 2;
    await page.mouse.move(box.x + box.width / 2, y);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 2 + 330, y, { steps: 15 });
    await page.mouse.up();
}

// Slide, and slide again if the screen was still animating in and missed it. A slow phone
// (a dozen Safari pages on one CI runner) can take longer than the wait to hide the slider
// after a slide that did register, so a retry only slides if the slider is still showing.
async function slideUntilGone(page) {
    const slider = page.getByRole('slider').first();
    for (let attempt = 0; attempt < 3; attempt++) {
        if (attempt > 0 && !(await slider.isVisible())) return;
        await swipe(page);
        if (await slider.waitFor({ state: 'hidden', timeout: 4000 }).then(() => true, () => false)) return;
    }
    throw new Error(`${page.person}'s slide did not register`);
}

async function callMeeting(caller, phones) {
    // In Playwright's WebKit a tap can go through but never be acknowledged, so click() hangs
    // until the meeting has moved on to voting (see tapGotIt). There it is sent from the page.
    const button = caller.getByText('CALL MEETING');
    if (isWebKit(caller)) {
        await expect(button).toBeVisible();
        await button.evaluate(element => element.click());
    } else {
        await button.click();
    }
    await readyUp(phones);
}

// Every phone slides at once, like a real room. One at a time, eleven Safari phones can take
// longer than the server's 90 s fallback, which then opens voting before the last ones slide.
async function readyUp(phones) {
    await Promise.all(phones.map(async (phone) => {
        try {
            await expect(phone.getByText('Go to the meeting spot', { exact: false })).toBeVisible();
            await slideUntilGone(phone);
        } catch (error) {
            // Say what this phone was showing, since CI screenshots aren't always reachable.
            const dialogs = await phone.locator('[role="dialog"]').allInnerTexts().catch(() => []);
            const text = await phone.locator('body').innerText().catch(() => '');
            console.log(`[${phone.person}] could not ready up. Open dialogs: ${JSON.stringify(dialogs)}. Screen: ${JSON.stringify(text.slice(0, 600))}`);
            throw error;
        }
    }));
}

// The end screen's Play Again. A phone that won a medal sees it full screen first, so close it.
async function playAgain(page, options) {
    const medal = page.getByTestId('my-medal');
    if (await appears(medal, 1500)) await page.getByRole('button', { name: 'See the round' }).click().catch(() => {});
    await page.getByRole('button', { name: /Play Again/ }).click(options);
}

// Each voter taps a name and confirms.
async function vote(votes) {
    for (const [phone, target] of votes) {
        await phone.getByText(target.person, { exact: true }).first().click();
        await phone.getByRole('button', { name: /^Vote for/ }).click();
    }
}

async function continueAfterResults(phones) {
    for (const phone of phones) {
        const button = phone.getByText('Continue');
        await button.click({ timeout: 20000 }).catch(() => {});
    }
}

// Vote the intruder out in one meeting; every phone ends on the crew victory.
async function voteOutIntruder(caller, phones, intruder) {
    await callMeeting(caller, phones);
    const someoneElse = phones.find(phone => phone !== intruder);
    await vote(phones.map(phone => [phone, phone === intruder ? someoneElse : intruder]));
    await continueAfterResults(phones);
    for (const phone of phones) await expect(phone.getByText('Crewmates Win!')).toBeVisible({ timeout: 30000 });
}

// The top of the round screen: CALL MEETING for crewmates, the active-effects strip for intruders.
function roundButton(page) {
    return page.getByText(/^CALL MEETING$/).or(page.getByTestId('active-effects'));
}

// Intruders play cards straight from their hand now (the vent is gone outside the tutorial),
// so this only checks the hand is up.
async function openVent(intruder) {
    await expect(intruder.getByTestId('active-effects')).toBeVisible();
}

// Tap "Got it" on a message dialog if one is up (card confirmations, taunts, notices).
async function dismissMessage(page) {
    const gotIt = page.getByRole('dialog').getByRole('button', { name: 'Got it' });
    if (await appears(gotIt, 2500)) await gotIt.click({ timeout: 3000 }).catch(() => {});
}

// The intruder taps a card in their hand by name, the way a thumb would.
async function playCard(intruder, action) {
    const card = intruder.getByTestId('hand-card').filter({ hasText: action }).first();
    if (!(await appears(card, 5000))) throw new Error(`${intruder.person} has no ${action} card`);
    await card.getByRole('button').first().click();
    // A card without a sheet waits two seconds (the undo window) before it plays.
    await sleep(2300);
}

// Write tasks from a phone's lobby Tasks tab (the host, or anyone once everyone can add tasks).
async function addTasks(page, count, prefix = `${page.person}'s task`) {
    await page.getByRole('button', { name: /^Tasks \(/ }).click();
    const added = [];
    for (let i = 0; i < count; i++) {
        const text = `${prefix} ${i + 1}`;
        await page.locator('#new-task-text').fill(text);
        const form = page.locator('#new-task-text').locator('xpath=ancestor::*[.//button[@title="Add task"]][1]');
        await form.getByTitle('Add task').click();
        await expect(page.getByText(text)).toBeVisible();
        added.push(text);
    }
    await page.getByRole('button', { name: /^Players \(/ }).click();
    return added;
}

async function expectLobby(page) {
    await expect(page.getByTestId('room-code')).toBeVisible({ timeout: 20000 });
}

// Close every page a test opened, so the next test starts with a quiet browser.
async function closeAll() {
    await Promise.all([...openContexts].map(context => context.close().catch(() => {})));
    openContexts.clear();
}

function expectNoPageErrors(pages) {
    for (const page of pages) expect(page.errors, `page errors on ${page.person}`).toEqual([]);
}

module.exports = {
    tapCreateNewGame, tapSabotage, lock, goOffline, goOnline, tapAndConfirm, expectTappable, PHONE, addExampleList, savedListCode, openPage, closeAll, skipTutorialPrompt, openPhones, openPhone, openReactor, createRoom, createRoomOnPhone, gatherRoom, readyUp, slideUntilGone, connectReactor, joinRoom, enterName, nextToAvatars, revealRoles, revealAllRoles, swipe, hold, callMeeting, vote,
    continueAfterResults, voteOutIntruder, playAgain, roundButton, addTasks, openVent, playCard, dismissMessage, expectLobby, expectNoPageErrors, sleep,
};
