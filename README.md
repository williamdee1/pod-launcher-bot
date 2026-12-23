# Pod Launcher (Discord bot)

Each day at `post_time` the bot posts a **Daily Pod Launcher** in your coordination channel: one green button per pod, with the start time (Discord shows it in each person's own time zone), the format, and who has signed up. On a day with no pods scheduled it posts nothing. If someone adds one later (`/pod add`, or a `/schedule add` that runs today), the launcher goes up then. Cancelling a day's last pod takes the launcher down.

- **Click a pod** to sign up. Click it again to leave. **Leave** takes you out of every pod you're in.
- At **5 players** (`thread_at`), the bot opens a thread for that pod and pings everyone in it. After that, joins and leaves are posted in the thread.
- **10 minutes before** the start (`lobby_minutes`), the bot posts a Draftmancer link in the thread: `draftmancer.com/?session=...`. The first person to open it becomes the host, sets the format and starts the draft.
- At the start time, the pod closes to sign-ups. A pod that never reached 5 players shows as "Didn't fill".
- **Notifications** gives or removes the `Pod Draft Queue` role, which each daily post pings.
- `/pod add name start format`: anyone can add an extra pod to today's launcher, for example `/pod add Bonus Pod 22:00 Final Fantasy`. It signs them up straight away.
- `/pod edit name`: change a pod on today's launcher (its start, format or name). Everyone signed up gets pinged about the change.
- `/pod cancel name`: cancel a pod on today's launcher.
- `/pod edit` and `/pod cancel` work for the pod's creator and for organisers.

## Matches, results and the site

- **Start matches.** The lobby message has a **Start matches** button (or use `/pod start` in the thread). Anyone in the pod, or an organiser, presses it once decks are built. Six players can choose a 3 v 3 team draft; otherwise it's `rounds` rounds of Swiss (3 by default).
- **Pairings.** Round 1 pairs across the table if the draft log is already in, otherwise at random. Later rounds pair players on the same points with no rematches, and the bye goes to the lowest player who hasn't had one. The pairings post pings the players and shows their Arena IDs if they've set them with `/profile`.
- **Results.** Each match has a button. Either player presses it and picks the score. They can change it until the next round is paired; organisers can change any result, even after the pod. When every match in a round is in, the next round is paired. After the last round, the bot posts the final standings and announces the winner in the channel.
- **Arena IDs.** The launcher has a **🔗 Link Arena ID** button, which opens a form for the Arena ID (checked: Name#12345) and an optional Draftmancer name. With `require_arena = true` (the default), pressing a pod without a linked ID opens that form first and signs you up when it's sent. With it off, you can join, but you're asked to link. Unlinked players get a ⚠️ on the launcher and "no Arena ID" in pairings, and their lobby and pairing DMs carry the link button.
- **DMs.** At the lobby time each player gets a DM with their own Draftmancer link, which joins under their Arena ID, or their `/profile` Draftmancer name, through Draftmancer's `userName` link parameter, so draft logs match people automatically. Each round they get their opponent and Arena ID with a report button; in round 1 there's also a deck-colours picker, used on the site ahead of the log's guess. After each result they get the score, a link back to the pairings and their opponent's deck on the site. `dms = false` in `config.toml` turns DMs off for everyone; `/profile dms:False` turns them off for one person.
- **`/pod help`** shows how it all works, with links to the guide and site.
- **Editing posted pods.** `/pod edit` changes any pod already on a launcher. `/schedule edit` also updates today's posted pod of that name, unless `today:False` is given, and tells its players.
- **`/pod drop`.** Drops you, or someone else if you're an organiser, from future rounds.
- **The host's log DM.** The lobby message has an **I'm hosting** button. When the matches start, the bot DMs the host, or whoever pressed Start matches if no one claimed it, how to download the Draftmancer log. They can simply drop the file into that DM: the bot attaches it to their latest pod from the last three days that needs one. If the log still isn't in when the pod finishes, the host gets one reminder, or the thread does if their DMs are closed.
- **`/pod log`.** Attach Draftmancer's draft log: Game Logs, then Download on the draft, giving a `DraftLog_....txt` file. The bot matches Draftmancer names to Discord people by `/profile draftmancer:`, then display or site name, then Arena name. It says who it couldn't place.
- **`/profile arena draftmancer name`.** Your Arena ID, shown in pairings and never on the site; your Draftmancer name; and the name the site shows.
- "Organisers" for results and drops means Manage Server, or the `organiser_role` once you set one.

**The site.** `docs/index.html` is a page that reads `data/index.json` and `data/pods/<slug>.json`. It has upcoming pods, past pods, each pod's standings, rounds, decks and pick-by-pick draft, player pages and a leaderboard. The bot builds those files from its database and commits them, along with everything in `docs/`, to the repo's **`gh-pages`** branch. GitHub Pages serves that branch. Railway only deploys `main`, so the bot's commits don't restart it. To turn this on, add two Railway variables:

1. `GITHUB_REPO` = `williamdee1/pod-launcher-bot`.
2. `GITHUB_TOKEN` = a fine-grained personal access token:
   1. Go to GitHub, then **Settings > Developer settings > Fine-grained tokens > Generate new token**.
   2. Under repository access, choose **Only select repositories** and pick `pod-launcher-bot`.
   3. Under permissions, set **Contents** and **Pages** to **Read and write**.
   4. Pick an expiry you're happy to renew.

The bot publishes once a minute when something has changed. The page then updates once GitHub Pages rebuilds, usually within a minute or two. Edits to `docs/` reach the site the next time the bot restarts, which happens after every push to `main`.

## Set icons and the guide

- A pod whose format is a Magic set gets that set's symbol on its button and in the launcher. The format can be the set's name (`Final Fantasy`) or its code (`FIN`), and names that start with one work too (`Final Fantasy Flashback`). The bot takes the symbol from Scryfall and saves it once as one of the bot's own emojis, named like `set_fin`. Cubes get 🧊; other formats keep the pod's emoji.
- The **Guide** button opens `guide_url`, which is `docs/guide.html` on the site.

## Changing the daily pods

The schedule of daily pods lives in the bot's database, so anyone allowed can change it from Discord, with no file edits or redeploys:

- `/schedule list`: everyone can see the daily pods, with times in their own time zone.
- `/schedule add name start format [days] [emoji]`: for example `/schedule add Late Pod 21:30 Reality Fracture weekdays`. If the pod is still to come today, it goes on today's launcher too.
- `/schedule edit name ...`: change a pod's start, format, days, emoji or name. Changes apply from the next launcher; use `/pod edit` for today's.
- `/schedule remove name`: stop posting a pod, also from the next launcher.

Days can be `daily`, `weekdays`, `weekends` or a list like `mon,wed,fri`. Times are in the server's time zone (`timezone` in `config.toml`). Pod names and formats autocomplete as you type, and you can also type a new format.

Who counts as an **organiser** is set by `organiser_role` in `config.toml`. Left empty, the default, that's everyone. Set it to a role name, like `"Pod Organiser"`, to limit organising to members with that role. Server admins can always organise.

The `[[pod]]` blocks in `config.toml` are only the starting schedule, used the first time the bot runs.
- `/pod here` and `/pod post` are for admins: the first picks the launcher channel, the second posts today's launcher straight away.

Sign-ups are kept in `pods.db`, so a restart loses nothing, and the buttons on old posts keep working.

## One-time setup

1. **Create the bot.**
   1. Go to https://discord.com/developers/applications, click **New Application** and name it (e.g. "Pod Launcher").
   2. Under **Bot**, click **Reset Token** and copy the token.
   3. Save the token in a file named `token.txt` in this folder, or in an environment variable named `POD_BOT_TOKEN`. Keep it secret: anyone with the token can run your bot.
   4. The bot doesn't use any privileged gateway intents, so leave them off.
2. **Invite it to your server.**
   1. Copy the **Application ID** from **General Information**.
   2. Open this link with the ID in place of `YOUR_ID`, then pick your server:
      `https://discord.com/oauth2/authorize?client_id=YOUR_ID&scope=bot+applications.commands&permissions=309506296832`
   3. The link grants these permissions: view channels, send messages, embed links, read message history, mention roles, manage roles (for the Notifications role), create public threads and send messages in threads.
3. **Check the settings.** Edit `config.toml`: the time zone, when the launcher posts, who can organise, and the starting pods. After the first run, change the pods with `/schedule` in Discord instead.
4. **Start the bot.** Install the libraries once with `pip install discord.py tzdata`, then run `python bot.py` in this folder.
5. **Pick the channel.** In your coordination channel (e.g. `#pod-draft-coordination`), run `/pod here`, then `/pod post` to put today's launcher up straight away.
6. **Fix the role order.** In Server Settings > Roles, drag the bot's role **above** `Pod Draft Queue`. The bot creates that role the first time someone clicks Notifications, or you can create it yourself first.

## Keeping it running

The bot only works while `python bot.py` is running. If that PC is off at `post_time`, the day's launcher goes up when the bot starts again, without the pods that have already started.

For a group that drafts every day, run it on a machine that's always on. This folder is set up for **Railway** (`railway.json`, `requirements.txt`, `.python-version`):

1. Put this folder in a GitHub repo of its own. `.gitignore` keeps `token.txt` and `pods.db` out of it.
2. In Railway, click **New Project > Deploy from GitHub repo** and pick that repo. It installs the requirements and runs `python bot.py`, restarting it if it stops.
3. In the service's **Variables**, add `POD_BOT_TOKEN` (your bot token) and `POD_DB` = `/data/pods.db`.
4. Right-click the service, choose **Attach Volume**, and set its mount path to `/data`. Without a volume, sign-ups and the launcher channel are lost every time Railway redeploys.
5. Once it's running, run `/pod here` in your channel again: the Railway copy starts with an empty database.

Stop the copy on your PC once Railway is running, or every button will be handled twice. To change settings in `config.toml`, edit it and push: Railway redeploys by itself. Pods are changed in Discord with `/schedule`.

Netlify won't work: it only runs short functions on demand, and the bot needs a program that stays connected to Discord all the time.

Logs go to `pod_bot.log`. `python test_flow.py` checks the whole flow offline, with no token or network needed.
