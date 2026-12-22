# Pod Launcher (Discord bot)

Each day at `post_time` the bot posts a **Daily Pod Launcher** in your coordination channel: one green button per pod, with the start time (Discord shows it in each person's own time zone), the format, and who has signed up.

- **Click a pod** to sign up. Click it again to leave. **Leave** takes you out of every pod you're in.
- At **5 players** (`thread_at`), the bot opens a thread for that pod and pings everyone in it. After that, joins and leaves are posted in the thread.
- **10 minutes before** the start (`lobby_minutes`), the bot posts a Draftmancer link in the thread: `draftmancer.com/?session=...`. The first person to open it becomes the host, sets the format and starts the draft.
- At the start time, the pod closes to sign-ups. A pod that never reached 5 players shows as "Didn't fill".
- **Notifications** gives or removes the `Pod Draft Queue` role, which each daily post pings.
- `/pod add name start format`: anyone can add an extra pod to today's launcher, for example `/pod add Bonus Pod 22:00 Final Fantasy`. It signs them up straight away.
- `/pod cancel name`: the pod's creator or an admin can cancel it.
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
3. **Set your pods.** Edit `config.toml`: the time zone, when the launcher posts, and one `[[pod]]` block per daily pod, with its time, format and days.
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

Stop the copy on your PC once Railway is running, or every button will be handled twice. To change pods, edit `config.toml` and push. Railway redeploys by itself.

Netlify won't work: it only runs short functions on demand, and the bot needs a program that stays connected to Discord all the time.

Logs go to `pod_bot.log`. `python test_flow.py` checks the whole flow offline, with no token or network needed.
