# Windows desktop edition

This Windows fork packages the miner and a native desktop interface into
`Twitch Drops Miner.exe` (desktop r14). Download the ZIP from this fork's
[Releases](https://github.com/Cavad/TwitchDropsMiner/releases), extract it and run the
executable from a permanent, writable folder.
Close any older miner instance first. Python and Docker are not needed to run it.

## Connect Twitch

The app signs in to Twitch inside its own window; no external browser is needed.

1. When there is no usable saved session, the app opens a **Sign in to Twitch** window
   by itself. Otherwise it reuses and renews the saved session without asking.
2. Sign in to Twitch in that window. Twitch verification steps, including captchas
   and emailed codes, appear in the same window. Prefer your Twitch username or email:
   Google may refuse **Continue with Google** inside app windows.
3. The window closes by itself once Twitch signs you in. The app then verifies the
   session and retrieves eligible campaigns. You do not need to visit the Twitch
   campaign page.

If you cancel the window, the app does not reopen it on its own; select
**Sign in to Twitch** on the Overview when you are ready. The sign-in window uses a
private, memory-only browser profile that is discarded when it closes. The app keeps
only the resulting session in its data folder; it never saves your password.

The app renews the session in the background with a hidden in-app page. If Twitch
rejects that renewal and Google Chrome or Chromium is installed, the app falls back to
an owned Chrome instance automatically. Chrome is optional.

The Overview shows sign-in, verification, campaign loading, and ready states.
Transient issuance or campaign-integrity/service failures get up to three fresh
verification attempts. Each attempt still checks the account and campaign response;
a captured session alone is not treated as a successful connection. Permanent
identity, authorization, storage, and stale-operation errors are not retried.

When a saved session is available and can be renewed, **Retry saved session** performs
fresh verification without another interactive sign-in. Twitch can still reject a
session. An error code with a stage and reason identifies where verification failed;
retrying does not guarantee acceptance by Twitch.

## Automatic queue and estimates

The **Mining queue** uses the existing eligibility, account-link, benefit, and game
preference rules. Selected game priorities remain first; eligible fallback games
follow the miner's deadline order. Desktop automatic mode favors earlier-expiring
campaigns within a game. Existing explicit reward-priority and temporary game-order
rules retain precedence. The miner discovers campaigns and switches eligible live
channels automatically. No manual Twitch campaign browsing is required.

Use **Settings** to order games. Mining list changes save immediately: adding,
removing or reordering a game, **Add to mining list** on a campaign card, and the two
checkboxes below the list. If a save fails, your edits stay in the list and **Retry**
sends them again. Disable **Mine only games in this list** to permit other eligible
games after the selected games. An empty strict list can leave the miner idle.

Games whose current campaigns need a linked game account that Twitch reports as not
linked show **Account not linked** in the Mining list. Their campaigns are skipped.
Select the game and choose **Link account**, or use **Link account on Twitch** on its
campaign card, to open the link page Twitch provides. Badge and emote campaigns do
not need a link. **Also try campaigns whose game account is not linked** mines them
anyway, but Twitch may not credit progress or deliver rewards. **Prioritize campaigns nearing expiry** is enabled by default and can
be disabled under **Desktop behavior**.

Watch-time estimates include unclaimed prerequisites. Budgeted finish times allocate
each prerequisite once in the displayed queue. **May fit** means the continuous
watch-time budget finishes before the deadline; **At risk** means it does not.
Times use the PC's local timezone. These are sequential planning estimates:
pauses, mining schedules, offline streams, changing eligibility and Twitch delays
can extend them, while simultaneous campaign progress can shorten them.

## Themes

Choose a theme in **Settings → Desktop behavior → Theme**. It applies immediately and
is remembered on this PC; other unsaved desktop options are not saved with it.

| Theme | Look |
| --- | --- |
| Midnight | The original violet night (default). |
| Resonant Tide | Sea-glass teal, pale foam and gold, with rippling echoes. |
| Neon Hollow | Acid yellow on black, hazard stripes, halftone and a retro TV. |
| Office | Light theme: white surfaces, blue accents and flat document art. |
| Starlit Rail | Deep indigo and gold, constellations and rails to the horizon. |
| Anomaly City | Magenta and cyan neon over a night skyline with glitches. |

Every page has its own artwork in every theme. The themes are original designs; some
borrow the general mood of a game's visual style, but they contain no official names,
logos, characters or art.

## Tray, notifications and Windows startup

- The **Tray** button hides the window while the miner continues running. The tray
  menu opens the window, pauses/resumes mining, or quits and stops the miner.
- **Minimize and Close to tray** is off by default. When enabled, those actions keep
  the miner running. **Quit and stop mining** still shuts it down. If no system tray
  is available, the app stays accessible and closing stops the engine.
- Local notifications for newly claimed rewards and session issues are enabled by
  default. Existing history does not produce a burst of old notifications. Repeated
  snapshots of the same claim or session failure are deduplicated. Windows notification
  settings may suppress display.
- **Launch with PC** is off by default and available in the EXE. Enabling it registers
  this executable for the current Windows user and starts it in the tray when you sign
  into Windows. While enabled, each launch re-registers the running executable if the
  startup entry is missing or points to an old location, so moving the folder and
  opening the app once keeps it working. Disable the option before deleting the
  executable.
- Select **Save desktop options** to apply these options. Reward preferences and the
  refresh interval use the separate **Save changes** action; the Mining list saves on
  its own. Unsaved drafts are retained while hidden in the tray.

## Data and verification limits

Settings, history and session files remain under
`%LOCALAPPDATA%\TwitchDropsMinerDesktop\data`. Desktop preferences live in the parent
folder; logs live in its `logs` folder. Keep session files private.

The packaged smoke check uses temporary data. It loads an offline page in the in-app
browser at the Twitch origin, opens and closes the sign-in window, and checks local
settings, engine startup and shutdown. When Chrome is installed it also checks the
owned-Chrome renewal fallback's protocol and cleanup. The report identifies the browser
mode (`in_app`). Neither mode authenticates to Twitch or verifies live drop accrual;
a real account is needed to confirm that Twitch accepts the in-app sign-in and renewal.
The executable is not code signed.

## Build on GitHub

The **Windows desktop EXE** Actions workflow runs on pushes to
`codex/windows-desktop`, or manually through **Run workflow**. It first runs the
full core regression suite on Linux, then native Qt/recovery/selection tests and
the EXE build on Windows x64 using Python 3.12. Core runtime dependencies come from
the unchanged `uv.lock`; desktop and packaging versions are pinned separately.

After a successful run, its **Twitch-Drops-Miner-Desktop-Windows-x64** artifact
contains the desktop ZIP and `SHA256SUMS`. The ZIP includes the EXE, usage guide,
license notices, build-verification report and source-commit/run provenance.
Downloading Actions artifacts requires a GitHub login; published release assets
can be downloaded normally. The workflow does not need Twitch credentials or
publisher secrets and does not log into Twitch.

## Watch progress and recovery

The overview shows the last time watch minutes increased in Twitch data since
connecting. The progress bar may also include locally estimated watch minutes.
After five minutes without confirmed progress on an eligible stream, the miner
refreshes the inventory. If progress remains unchanged for another three minutes
of eligible watching, it tries one alternate channel for the same reward, when
available. It preserves manual channel selections. If no alternate is available
or progress still does not advance after five more minutes, the overview and
optional tray notification flag the stall. Paused and scheduled-off time does
not count toward the watchdog.

When the miner is idle, the overview distinguishes campaign loading, an empty
strict Mining list, missing account links, and a lack of eligible live streams.
If Twitch session verification fails, **Copy diagnostics** copies fixed error
codes and status fields without copying session files, usernames, or raw logs.

## Overnight recap

Open **Activity** to see the current or most recent overnight window, from
22:00 to 08:00 in the PC's local time. The recap shows observed increases in
Twitch-confirmed minutes for the current reward, claims recorded by this miner,
time waiting for eligible live streams, and campaigns observed expiring with
unfinished rewards in the queue. Parallel reward progress is not added together.
Time when the app was closed, asleep or disconnected does not count as waiting.
Activity is saved locally per Twitch account and is collected from this desktop
version onward.

Use the date selector in **Activity** to revisit recorded nights from the last
seven local overnight windows, including the current or most recent night.
Existing r8 recap data is included if it falls within that period.

## Campaign troubleshooting

In **Campaigns**, select **Why am I not earning this?** for a reward-by-reward
check of the watch window, account link, prerequisites, mining rules, and
eligible streams currently tracked by the miner. A tracked eligible stream is
an opportunity to earn progress. Check **Now Mining** for the current reward.
