# Moderation Bot

Production-oriented Discord moderation bot: Python 3.11+, discord.py 2.x, SQLite (aiosqlite), slash commands only.

## Architecture

| Layer | Files | Responsibility |
|---|---|---|
| Commands | `cogs/*.py` | One cog per feature; thin: validate → act on Discord → persist → log → reply |
| Permissions | `config.py`, `core/permissions.py`, `core/checks.py`, `core/help.py` (`/help`) | Tiers → permission keys, DB grants, `@require_permission("key")` |
| Cases | `core/cases.py` | Sequential per-guild case IDs, warnings, active mutes, audit trail (all transactional) |
| Logging | `core/modlog.py` | Embeds to the log channel; never raises |
| Scheduler | `core/scheduler.py` | Expires temporary mutes, renews permanent ones, catches up after downtime |
| UI | `core/case_ui.py`, `core/appeal_ui.py`, `utils/pagination.py`, `utils/views.py` | Buttons, select menus, modals; owner-only, permission re-checked on click |
| Storage | `database/` | Single serialised aiosqlite connection, `transaction()`, versioned migrations |

Flow of a moderation command: global `defer` (3-second safety) → permission check → target validation (self / bot / server owner / role hierarchy / bot hierarchy / bot permissions) → per-target action guard (no double execution) → Discord API call → DB transaction → log embed → ephemeral reply. DMs are sent best-effort and retracted if the action then fails.

Notes: `core/modlog.py` is named so to avoid clashing with Python's `logging`. Warnings are cases with `action='warn'`; removing one marks it revoked (history is kept).

## Database

`cases` (case_id unique per guild, target_id NULL for purge/slowmode, expires_at, active, JSON metadata) · `case_counters` (never reuses IDs) · `active_mutes` (NULL expiry = permanent) · `command_permissions` (role grants) · `guild_config` (punishment log channel) · `case_audit` (every edit/revoke/delete, survives deletion) · `guild_settings` (channels / roles / categories) · `case_evidence` · `appeals` · `tickets` + `ticket_counters`. Schema version lives in `PRAGMA user_version`; add changes as `database/migrations/002_*.sql`.

## Permission system

Keys: `ban unban kick softban mute unmute purge slowmode warn warnings modlogs warnings.remove warnings.clear warnings.edit modlogs.edit modlogs.delete appeals ticket ticket.config config reactionroles`.

1. Put role IDs in `.env` (`ROLE_DEVELOPER`, `ROLE_HEAD_ADMIN`, `ROLE_ADMINISTRATOR`, `ROLE_SENIOR_MODERATOR`, `ROLE_MODERATOR`, `ROLE_TRIAL_MODERATOR`, comma-separated).
2. Change what a tier may do in `TIER_PERMISSIONS` in `config.py`.
3. Runtime extras: `/config grant permission role`, `/config revoke`, `/config permissions`.

`OWNER_ID` (and the server owner, unless `GUILD_OWNER_BYPASS=false`) bypass checks. Discord's Administrator permission grants nothing. Hierarchy: nobody can act on themselves, the bot, the server owner, or members whose top role is ≥ theirs (owner exempt); the bot's own top role must be above the target. Only the owner can grant `config`.

Default tiers (highest first; each tier can do everything the ones below it can):

| Tier | Adds |
|---|---|
| Developer | everything; only a Developer can moderate a Developer |
| Head Administrator | everything, incl. `/config`, `modlogs.delete`, ticket setup |
| Administrator | `ban`, `unban`, `reactionroles` |
| Senior Moderator | `softban`, clear all warnings, edit case reasons |
| Moderator | `kick`, `mute`/`unmute`, `purge`, `slowmode`, remove/edit warnings, appeals, `/ticket` staff commands |
| Trial Moderator | `warn`, `/warnings`, `/modlogs`, `purge` |

`/staff` posts the staff line-up (members grouped by their highest tier) for everyone to see; it has a 30-second cooldown per member.

`/help` is open to everyone and private to the person who runs it. It reads the member's roles and shows only the commands they can use, then a **Locked for you** list with the ranks that unlock each one. `/help command:<name>` (with autocomplete) explains one command: how to use it, the rules that apply, what each of the member's roles allows inside it (for example which `/modlogs` buttons they get, or whether they can accept ban appeals) and who else can use it. Guides: `appeals`, `tickets`, `feedback`, `permissions`. Options and descriptions are read from the commands themselves; the permission keys and notes live in `core/help.py`. **When you add a command, add its entry to `TOPICS` there** - a test fails until you do.

## Setup

1. https://discord.com/developers/applications → **New Application** → copy the **Application ID** (`CLIENT_ID`).
2. **Bot** tab → **Reset Token** (`DISCORD_TOKEN`) → enable **Server Members Intent** and **Message Content Intent** (both required; the latter is used to show the text of edited / deleted messages in the message log).
3. Invite URL (scopes `bot applications.commands`; permissions: View Channels, Send Messages, Embed Links, Read Message History, Manage Messages, Pin Messages, Manage Channels, Manage Threads, Attach Files, Kick Members, Ban Members, Moderate Members, View Audit Log):
   `https://discord.com/oauth2/authorize?client_id=YOUR_CLIENT_ID&scope=bot+applications.commands&permissions=2253191383215254`
4. **Move the bot's role above every role it should moderate** (Server Settings → Roles).
5. Install and configure:
   ```
   python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   cp .env.example .env     # fill in token, client ID, OWNER_ID, role IDs
   python bot.py
   ```
6. Commands are registered on start (`SYNC_COMMANDS=true`). With `DEV_GUILD_ID` set they appear instantly in that server; otherwise globally (up to ~1 hour). Don't mix both for the same server or commands show twice.
7. In Discord run `/config punishmentlog #mod-logs`, then `/config view` to verify.

Automated offline tests: `python -m unittest discover -s tests -v`

## Test checklist

- [ ] `/config view` shows the log channel and every bot permission as `yes`
- [ ] `/ban` member (DM received; case + log embed; shows in `/modlogs`); `/ban` by ID of someone not in the server; banning an already-banned user is refused
- [ ] `/unban <id>`: works; unbanned non-banned ID is refused; ban case becomes "Lifted"
- [ ] `/kick`; `/softban` (user removed, messages deleted, NOT banned afterwards, DM received)
- [ ] `/mute 10s`, `5m`, `1h`, `28d`; `29d` refused; `abc` refused; `permanent` works
- [ ] `/mute 10m` then `/mute 5m` on the same member → they now have ~15m left (case shows "Extended"); a second `/mute` on a permanent mute is refused; a new `permanent` mute replaces a timed one
- [ ] Mute expiry: `/mute 1m`, wait ≤ 90 s → timeout removed, automatic "Unmute" case + log entry
- [ ] Restart bot during a mute; mute still tracked; one that expired while offline is closed on startup
- [ ] Remove a timeout through Discord's member menu → "Mute removed outside the bot" log, permanent mute not re-applied
- [ ] Permanent mute + leave/rejoin → mute re-applied
- [ ] `/unmute` a muted member; unmuting a non-muted member gives a clear message
- [ ] `/purge 10`, with `user`, with messages older than 14 days (not deleted), pinned messages skipped
- [ ] `/slowmode 0s|5s|30s|1m|6h`; `7h` refused; other `channel`
- [ ] `/warn` ×3 → DM, count; `/warnings` pages, open one, **Remove warning**, **Clear all** (confirm prompt)
- [ ] `/modlogs`: Prev/Next, select a case, **Edit reason**, **Revoke/Restore** (warnings), **Delete**; each posts to the log; `/case 5`
- [ ] A staff member without the role gets an ephemeral "no permission"; another user pressing your buttons is refused
- [ ] Moderator cannot act on equal/higher role, themselves, the bot or the server owner
- [ ] Bot role placed below target → clear hierarchy error + "failed" log entry
- [ ] Remove the bot's Embed Links in the log channel → commands still work, reply warns that logging failed
- [ ] DMs closed on target → action succeeds, reply says DM failed
- [ ] Tickets: `/ticket log`, `/ticket discord role:@Support`, `/ticket panel`; open one of each type with an alt account (private channel, form answers shown, staff role pinged); **Claim**, then **Close** -> transcript in the log + DM, channel locked; **Delete** removes it; a 4th open ticket is refused; `/ticket list`, `/ticket stats`, `/ticket forceclose` (inside a ticket and by number); delete a ticket channel by hand and check `/ticket list` no longer shows it
- [ ] `/config grant` a role `warn`, test it; `/config revoke`
- [ ] `/warn` with an image evidence: appears in the channel reply, the log channel and `/modlogs` (detail view)
- [ ] `/warnings` -> open a warning -> **Edit reason** changes it and logs the edit
- [ ] Punishment confirmations are normal channel messages (no "Dismiss message"); a denied command's error is private
- [ ] `/logs messages` + `/logs members`: edit and delete a message, join/leave with an alt account
- [ ] Stop and restart the bot: all cases/warnings/config still there

## Deployment

**Commands showing twice?** Discord keeps one list of commands per server and one global list. With `DEV_GUILD_ID` set the bot uses the per-server list and removes any leftover global commands on start-up; with it empty it uses the global list. Set the *same* `DEV_GUILD_ID` on your host (Railway: Variables) as in your local `.env`, redeploy once, then restart Discord (Ctrl+R).

Linux systemd example (`/etc/systemd/system/modbot.service`):
```
[Unit]
Description=Discord moderation bot
After=network-online.target
[Service]
WorkingDirectory=/opt/moderation-bot
ExecStart=/opt/moderation-bot/.venv/bin/python bot.py
Restart=always
RestartSec=5
User=modbot
[Install]
WantedBy=multi-user.target
```
Back up `data/moderation.db` (SQLite WAL: use `sqlite3 data/moderation.db ".backup backup.db"`). Logs go to `logs/bot.log` (rotating). Once commands are registered you can set `SYNC_COMMANDS=false`. Keep `.env` out of git.

## Evidence, avatars and replies

* `/warn`, `/ban`, `/kick`, `/softban` and `/mute` accept up to three image attachments (`evidence`, `evidence_2`, `evidence_3`; PNG/JPG/GIF/WEBP, 8 MB each). They are stored under `data/evidence/` (back this folder up together with the database), posted with the case in the moderation log, and shown again in `/modlogs`, `/warnings` and `/case`. Deleting a case deletes its evidence.
* Confirmations for punishments are posted publicly in the channel (`PUBLIC_REPLIES=true`); configuration changes (`/config grant`, `/config revoke`, `/config punishmentlog`, `/channel appeals`, `/feedback setup`, `/feedback disable` and the `/ticket` setup commands) are confirmed publicly too; errors, `/modlogs`, `/warnings`, `/config view` and `/config permissions` stay private. Set `PUBLIC_REPLIES=false` to make everything private again.
* Embeds show the member's and moderator's profile pictures; DMs show the server icon.

## Appeals

1. A staff member with `config` runs `/channel appeals #appeals` (run it without a channel to turn appeals off).
2. From then on every **ban** and **mute** DM has an **Appeal** button. The member fills in a short form (what happened, why it should be lifted, optional extra info) and it is posted in the appeals channel as an embed with **Accept**, **Deny** and **Punishment log** buttons.
3. **Accept** unbans / unmutes the member (recorded as a normal unban / unmute case that mentions the appeal). **Deny** keeps the punishment. Both ask for an optional message that is sent to the member by DM, and both update the staff message so it can't be answered twice.
4. **Punishment log** opens the member's `/modlogs` (needs `modlogs`).
5. A **denied** appeal (including an automatic denial) is final for that ban / mute: it can never be appealed again. A newer ban / mute is a new punishment and can be appealed. One pending appeal per member.

Permissions: answering needs `appeals` (administrators and moderators by default). Accepting a ban appeal additionally needs `unban`, accepting a mute appeal needs `unmute`, so by default moderators can answer mute appeals and administrators both. The buttons keep working after restarts. Members who were punished *before* appeals were switched on have no button in their old DMs; the button always refers to the member's *current* ban / mute.

## Suggestions and bug reports (feedback)

Members post in two **forum channels**; the bot gives every post an ID (`S-0042` for suggestions, `B-0017` for bugs), tags it, adds a status message with vote buttons and sends a card to staff. The card moves along: **staff review** -> **high staff review** -> **developer queue**.

**Channels** (all private except the two forums): a suggestions forum, a bug reports forum, `#staff-reviews`, `#high-staff-reviews`, `#developer-queue`. Decisions are logged in the bot log channel, or in a separate **review logs** channel if you set one with `/feedback reviewlogs` (then *all* feedback logs go there).

Setup (needs `config`):

1. Create the channels. Give the bot **View Channel, Embed Links, Send Messages** in the three text channels and **View Channel, Send Messages in Threads, Embed Links, Manage Threads, Read Message History, Pin Messages** in the forums, plus **Manage Channels** in them while you run `/feedback setup` (creating tags needs it; afterwards you can remove it, or create the tags by hand and skip it). In each forum leave **Require tags** switched off.
2. `/feedback setup` with the channels (you can run it in several steps; only the ones you give are changed). It also creates the status tags in the forums. Posts are picked up once `staff_reviews`, `high_staff_reviews` and `developer_queue` are all set.
3. Give someone the developer buttons: `/config grant permission:feedback.dev role:@Developer`.
4. Optional: `/feedback reviewlogs channel:#review-logs` sends every feedback log (decisions, setup changes) there instead of the moderation log. Run it without a channel to go back to the moderation log.
5. `/feedback view` shows what is still missing and who can do what.

Permissions: `feedback` (staff review: Moderator and up), `feedback.high` (approve / decline / `/feedback reopen`: Senior Moderator and up), `feedback.dev` (developer buttons: Developer and Head Administrator). Change the defaults in `TIER_PERMISSIONS` in `config.py` or with `/config grant`.

Flow:

* **Staff card**: Claim, Forward (optional note for high staff), Request Details (asks the author, status *Needs Information*; the author's next message in the post sends it back to staff; no reply for 7 days closes it), Duplicate (links the original, `S-0012` or a link), Reject (reason), and for bugs Can't Reproduce.
* **High staff card**: Approve / Confirm (asks for the **priority** 1-5 of a suggestion or the **severity** 1-5 of a bug) or Decline. Review cards update automatically after every vote; the staff card shows when it was last refreshed.
* **Developer card**: Start, Done, Defer, Won't Do. `/feedback queue` lists the queue, highest priority first.
* Finished posts (rejected, duplicate, declined, done, won't do) are locked and archived; `/feedback reopen` sends any post back to staff review.
* The author gets a DM (or a ping in the post if DMs are closed) on every real status change. Staff can't review their own posts; only the claimer (or high staff) can act on a claimed post. Votes: suggestions get up / down, bugs get "me too"; authors can't vote on their own post.
* Reminders: every 5 days each review channel gets a list of posts 3 or more days in review. From 5 days it pings the claimer, or if unclaimed Senior Moderator (staff) / Head Administrator (high staff). Only the tier roles from `.env` are used. Posts past 7 days are listed last as "older than 7 days" and still ping. Timings are the `FEEDBACK_REMIND_*` constants in `config.py`.

Other commands: `/feedback info`, `/feedback list`, `/feedback disable`. A forum holds 20 tags; the bot needs 16 (suggestions) or 17 (bugs).

## Tickets

Setup (each command needs `ticket.config`, by default Head Administrators):

1. `/ticket log #ticket-log` - opened / claimed / closed events and the transcripts go here (optional but recommended).
2. `/ticket discord`, `/ticket ingame`, `/ticket staffreport` - give each type (**Discord Support**, **Ingame Support**, **Report a Staff**) its **staff role** (pinged, can see the ticket) and, optionally, its **category**. Run one without options to see its current settings; `reset: True` clears them.
3. `/ticket category` - default category for types that have none of their own.
4. `/ticket panel #channel` - posts the message with the **Discord Support**, **Ingame Support** and **Report a staff** buttons (custom `title` / `description` optional).

How it works: a button opens a short form (different questions per type); submitting creates a private channel such as `discord-support-0042` (`ingame-support-…`, `staff-report-…`) that only the member, that type's staff role and anyone with the `ticket` permission can see. Inside it, **Claim** (staff) marks who is handling it and **Close** (staff or the ticket owner, with an optional reason) saves a text transcript to the ticket log, DMs it to the member and locks the channel. Staff can then **Reopen** or **Delete** it; closed channels are deleted automatically after 7 days. A member cannot open a new ticket while a closed one still exists. A member can have 3 open tickets at once (`TICKET_MAX_OPEN` in `config.py`).

Staff commands (`ticket` permission: administrators and moderators by default): `/ticket list [status] [user]`, `/ticket stats` (open / closed, last 7 days, average time to close, tickets per type, most active claimers) and `/ticket forceclose [reason] [number]` (inside a ticket, or by number). The buttons keep working after restarts. A ticket channel that is deleted by hand is closed automatically so it doesn't count against the member's limit. The bot needs **Manage Channels** and **Attach Files** (see the invite URL); it needs Manage Roles to lock closed tickets.

## Reaction roles

Give the bot **Manage Roles** and put its role above every role it should hand out.

`/reaction-role create [channel]` opens a private builder with a live preview. Add roles from the menu, then use **Edit text** (title, body, colour, image, footer), **Edit button** (text, emoji, colour), **Change mode** (toggle / single choice / get only) and **Add embed** (up to 3, each posted as its own message). Press **Post**. Also: `/reaction-role edit`, `delete`, `list`. Buttons keep working after a restart.

Staff roles (ranks and `/config grant` roles) and roles with moderation permissions are always refused. Needs the `reactionroles` permission (Administrator and up by default).

## Event logs

`/logs messages #channel` (edits, deletions, bulk deletions with a text file of the cached messages) and `/logs members #channel` (joins with account age, leaves with roles and any kick/ban case). `/logs server #channel` (channel, role, member, invite, emoji and server setting changes from the audit log, plus voice join / leave / move; needs **View Audit Log**) and `/logs bot #channel` (startup, commands used, unexpected errors, setup changes). The punishment log (`/config punishmentlog`) only receives punishments, appeals and case changes. Run the command without a channel to switch a log off; `/logs status` lists all log channels. All need the `config` permission. Messages sent before the bot started can't show their old text.

## Customising messages

The appeal line at the bottom of member DMs comes from `APPEAL_TEXT` in `.env` (empty = hidden). Layout and wording of every embed live in `utils/embeds.py`.

## Extending (automod)

Add `automod/` with cogs that listen to events and call the same services: `bot.cases.create(action="automod_spam", ...)`, `bot.modlog.log_case(...)`, `bot.guard`, `core.checks`. Register them in `EXTENSIONS` in `bot.py`. `cases.action` is free text, so no migration is needed for new action types (add a label/colour in `utils/embeds.py`). Message-content filters will additionally need the Message Content intent.
