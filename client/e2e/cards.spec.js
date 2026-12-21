// The intruder's cards, played from the vent the way a person would: tap the card.
const { test, expect } = require('@playwright/test');
const h = require('./helpers');

test.afterEach(h.closeAll);

test('taunt, fake task, EMP and self report reach the other phones', async ({ browser }) => {
    const phones = await h.openPhones(browser, ['Sam', 'Alex', 'Jules', 'Riley']);
    const reactor = await h.openReactor(browser);
    await h.gatherRoom({
        host: phones[0], phones, reactor,
        settings: {
            startingCards: 4, cardDrawChance: 0,
            deck: { 'Taunt Message': 1, 'Fake Task': 1, 'EMP': 1, 'Emergency Meeting': 1 },
        },
    });
    await phones[0].getByText('Start Game').click();
    const intruder = await h.revealRoles(phones);
    const crew = phones.filter(phone => phone !== intruder);
    const [target] = crew;

    // Taunt: the chosen crewmate gets the message.
    await h.openVent(intruder);
    await h.playCard(intruder, 'Taunt Message');
    const taunt = intruder.getByRole('dialog', { name: 'Send Taunt' });
    await taunt.getByRole('combobox').selectOption({ label: target.person });
    await taunt.getByRole('textbox').fill('I saw you skip that task');
    await taunt.getByRole('button', { name: /Send Taunt/ }).click();
    await expect(target.getByText('I saw you skip that task')).toBeVisible();
    await expect(intruder.getByText(`Taunt sent to ${target.person}`)).toBeVisible();
    await h.dismissMessage(intruder);

    // Fake task: the game hands it as a Priority task to the crewmate most due one, and says who.
    // Finishing it gives the trick away.
    await h.playCard(intruder, 'Fake Task');
    const fake = intruder.getByRole('dialog', { name: 'Send Fake Task' });
    await fake.getByRole('textbox').fill('Count the spoons in the kitchen');
    await fake.getByRole('button', { name: /Send Task/ }).click();
    const sent = intruder.getByText(/Fake task sent to /);
    await expect(sent).toBeVisible();
    const fooledName = /Fake task sent to (.+?)\./.exec(await sent.textContent())[1];
    const fooled = crew.find(phone => phone.person === fooledName);
    await h.dismissMessage(intruder);
    await expect(fooled.getByTestId('priority-task')).toContainText('Count the spoons in the kitchen');
    await h.sleep(1500);
    await fooled.getByTestId('priority-task').getByRole('button').first().click();
    await h.swipe(fooled);
    await expect(fooled.getByText('FAKE TASK!')).toBeVisible();

    // EMP: every crew phone goes down for a while.
    await h.playCard(intruder, 'EMP');
    await h.dismissMessage(intruder);
    for (const phone of crew) await expect(phone.getByText('Devices down'), phone.person).toBeVisible();
    for (const phone of crew) await expect(phone.getByText('Devices down'), phone.person).toBeHidden({ timeout: 90000 });

    // Self report: the intruder calls a meeting with a card.
    await h.playCard(intruder, 'Emergency Meeting');
    for (const phone of phones) await expect(phone.getByText('EMERGENCY'), phone.person).toBeVisible();
    await expect(reactor.getByText(/called it/)).toBeVisible();

    h.expectNoPageErrors([...phones, reactor]);
});

test('area denial locks the denied room and keeps new tasks out of it', async ({ browser }) => {
    const phones = await h.openPhones(browser, ['Sam', 'Alex', 'Jules', 'Riley']);
    await h.gatherRoom({
        host: phones[0], phones,
        settings: { startingCards: 1, cardDrawChance: 0, deck: { 'Area Denial / Location': 1 } },
    });
    await phones[0].getByText('Start Game').click();
    const intruder = await h.revealRoles(phones);
    const crew = phones.filter(phone => phone !== intruder);

    await h.openVent(intruder);
    await h.playCard(intruder, 'Area Denial');
    const effect = intruder.getByTestId('active-effect').filter({ hasText: 'Area Denial' });
    await expect(effect).toBeVisible();
    const denied = (await effect.locator('.sg-fx__where').textContent()).trim();

    // Every crew phone locks that room's tasks right away, with nobody tapping anything.
    for (const phone of crew) {
        await expect(phone.locator('[data-testid="hand-task"]:not(.is-locked)').getByTestId('task-location').getByText(denied, { exact: true }), phone.person).toHaveCount(0);
    }

    // Tasks already in that room lock, and every task dealt while it's active is somewhere else.
    const worker = crew[0];
    const openTasks = worker.locator('[data-testid="hand-task"]:not(.is-locked)');
    for (let i = 0; i < 4; i++) {
        await h.swipe(worker);
        await h.sleep(2000);
        await expect(worker.getByTestId('current-task')).toBeVisible();
        await expect(openTasks.getByTestId('task-location').getByText(denied, { exact: true })).toHaveCount(0);
    }

    h.expectNoPageErrors(phones);
});
