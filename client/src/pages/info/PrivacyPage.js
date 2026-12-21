import React from 'react';
import { usePageMeta } from '../../seo/usePageMeta';
import SeoPageLayout from '../seo/SeoPageLayout';
import './InfoPage.css';

function PrivacyPage() {
    usePageMeta({
        title: 'Privacy | Sus Party',
        description: 'What Sus Party stores, why, and how to delete it. Nobody needs an account to play; signing in keeps your task lists and game stats.',
        canonical: 'https://susparty.com/privacy',
    });

    return (
        <SeoPageLayout className="info-shell">
            <main className="info-page">
                <header className="info-header">
                    <p className="info-eyebrow">Privacy</p>
                    <h1 className="info-title">What Sus Party keeps</h1>
                    <p className="info-lead">
                        Players join with a name and a room code. Nobody needs an account to play.
                    </p>
                </header>

                <section className="info-body info-prose">
                    <h2>Playing a game</h2>
                    <p>
                        The name and photo a player picks are used for that room only. A photo is deleted when the
                        player leaves or the room closes, and is never kept longer than 12 hours. The server keeps game records (how many players, how long a round took, who won) so we
                        can see what works and fix what doesn't, and its request logs, which include IP addresses, are
                        kept for two weeks. We use no ads and no third-party tracking scripts.
                    </p>
                    <p>
                        To count how many players come back, your phone remembers when it last played. When a round
                        starts it tells us only whether it is new or returning, how many days it has been, and
                        whether it has hosted before. It sends no ID, so we can't tell which phone it is. Clearing
                        this site's data in your browser erases it.
                    </p>

                    <h2>Accounts</h2>
                    <p>
                        Anyone 13 or older can sign in, with Google or with a code sent to their email, so their saved
                        task lists and game stats follow them to any phone or laptop. Signing in is optional; the game
                        works the same without it. For an account we keep:
                    </p>
                    <ul>
                        <li>your email address,</li>
                        <li>your Google account ID and first name, if you signed in with Google,</li>
                        <li>when you made the account and last used it,</li>
                        <li>which task lists are yours,</li>
                        <li>your game stats (below).</li>
                    </ul>
                    <p>
                        That's all. We don't get your contacts, photos or anything else from Google. We only email you
                        the sign-in codes you ask for; we never send marketing email and never share or sell your
                        address. Sign-in codes are sent through our email provider, Resend.
                    </p>
                    <p>
                        Staying signed in uses one cookie, for 90 days after you last visit. It is only used for
                        signing in.
                    </p>

                    <h2>Game stats</h2>
                    <p>
                        When you play while signed in on that phone, each game you finish adds one line to your stats:
                        when it ended, whether you were crew or intruder, whether your side won, whether you made it to
                        the end, how many players were in the game, and what you did (tasks done, cards played, meetings
                        called, votes). It never holds the other players' names or photos, the room code, or anything
                        about your phone. If you win a round award (a medal), your stats keep the medal's name and
                        when you won it, never what it was for or who else was in the game. Only you can see your
                        stats, on <a href="/account/stats">My stats</a>. No stats like these are kept for anyone who
                        isn't signed in. The medals on the end screen are worked out in memory for that round and are not
                        kept for anyone who isn't signed in.
                    </p>

                    <h2>Deleting your account</h2>
                    <p>
                        Go to <a href="/account">My lists</a> and tap Delete my account. Your email, Google ID,
                        sign-in and game stats are deleted right away. Task lists you made still open with their code (people you shared
                        them with may be using them), but they are no longer linked to you.
                    </p>

                    <h2>Questions</h2>
                    <p>
                        Email <a href="mailto:support@susparty.com">support@susparty.com</a>.
                    </p>
                </section>
            </main>
        </SeoPageLayout>
    );
}

export default PrivacyPage;
