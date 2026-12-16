# Self-hosting the portal

How to run the portal for your own competition: the processes, the Authentik setup it needs, the optional
integrations, Discord and Zulip, and every setting. Settings are environment variables; `.env.example` lists them all,
and the [settings reference](#settings-reference) gives each one's default and meaning.

## The processes

One image (`ghcr.io/wccomps/wccomps-portal`) runs three processes against one Postgres database. They must run the same
version, since they share the models.

| Process | Command | What it does | Liveness |
|---|---|---|---|
| web | `gunicorn portal.wsgi:application` (the image's default) | The portal's pages: tickets, scoring, inject grading, packets, registration, the ops pages. Its entrypoint (`web/entrypoint.sh`) first runs `manage.py prepare_database`: migrations under a lock, then teams 1 to `MAX_TEAMS` if there are none. | `GET /livez/` (no database); `GET /health/` also queries the database |
| worker | `python -m worker` | The competition timer (scheduled starts and stops, the end countdown, and the preflight report: Quotient's latest preflight round, queued for the ops channel 30 and 10 minutes before a scheduled start), the Authentik group refresh every 5 minutes, the Quotient metadata sync every 5 minutes (15 while Quotient is unreachable), which also reads Proxmox and pushes to aweful-proxy, the expired session cleanup (Django's clearsessions) every hour, and the worker queue: Nextcloud accounts and the Quotient sync a competition start queues. It talks to no chat system. | `python -m core.health worker` |
| chat | `python -m chat` | A runner for each configured chat backend, in one event loop: the Discord bot when `DISCORD_BOT_TOKEN` is set, the Zulip runner when `ZULIP_SITE`, `ZULIP_BOT_EMAIL` and `ZULIP_API_KEY` are all set. It exits at once when neither is configured. | `python -m core.health chat` |

The web server, the worker and the chat process refuse to start (`web/portal/required.py` `refuse_to_start`), naming
every reason at once, while:

- any of `AUTHENTIK_URL`, `DEFAULT_FROM_EMAIL`, `ORG_NAME` or `ORG_SHORT_NAME` is empty;
- `DJANGO_SECRET_KEY` is unset, the placeholder `.env.example` ships, shorter than 50 characters, or made of fewer
  than 5 distinct characters (Django's own `security.W009` rule);
- a service URL whose requests carry a credential isn't https: `AUTHENTIK_URL`, `AUTHENTIK_OIDC_URL`, and when set
  `NEXTCLOUD_URL`, `QUOTIENT_API_URL`, each host in `PROXMOX_API_URL`, and `AWEFUL_PROXY_URL` when
  `AWEFUL_PROXY_TOKEN` is set. A service reached over a network nobody else can read (an in-cluster address) may be
  plain http when `ALLOW_HTTP_URLS` names its setting, such as `ALLOW_HTTP_URLS=AWEFUL_PROXY_URL`.

A yes/no setting (`DJANGO_DEBUG`, `TRUST_CF_CONNECTING_IP`, `PROXMOX_VERIFY_SSL`, `EMAIL_USE_TLS`, `EMAIL_USE_SSL`)
takes `true`/`false`, `yes`/`no`, `on`/`off` or `1`/`0` in any case; empty is its default, and any other value stops
every process, so a typo can't quietly turn certificate checks or STARTTLS off.

Run exactly one worker and exactly one chat process per deployment. Each queue consumer, at its start, puts back the
tasks its backend left half done (`recover_stranded` in `web/core/task_queue.py`); a second copy would take a task the
first is still running and run it twice, and the worker's timer and sync loops would run twice too. Web can have
several replicas.

### Upgrading Orange grading

Drain older processes before applying scoring migration 0056 and Orange migration 0013. Earlier approvals keep
their recorded scores and descriptions. On checks that still have an assignment approved before the upgrade,
you can edit labels but not scoring rules. Newly approved assignments count directly toward scores. In the
Scoring export's `orange_checks` dataset, use the source and ID together to identify a score.

If an earlier score for the same team and check blocks approval, compare the original grading records first.
Keep the existing award if it already covers that work. Only for a separate adjustment, check **Independent
adjustment** on the old score in Django admin, save and retry approval.

Older readers omit assignment-only awards. Orange 0013 refuses reversal once such awards exist or an assignment
has no assignee. Keep a pre-upgrade backup.

### With Docker Compose

`docker-compose.yml` runs Postgres, web and the worker; the chat process is under the `chat` profile.

```bash
cp .env.example .env                  # fill it in
docker compose up -d                  # Postgres, web and worker from the published image
docker compose --profile chat up -d   # also the chat process, once DISCORD_BOT_TOKEN or the ZULIP_* trio is set
```

`docker compose up -d --build` runs the checkout instead; `PORTAL_TAG` picks the published tag (a `sha-<commit>` tag
pins one build; `main` moves with every merge). Compose's Postgres refuses to start until `DB_PASSWORD` is set, and its
image is pinned by digest.

Compose publishes the web app on `127.0.0.1:8000` (`WEB_PORT`), for the reverse proxy below on the same host. Docker's
port rules get past host firewalls such as ufw, so publish it wider (`WEB_PORT=8000`, every interface) only on
purpose: a client that reaches gunicorn directly skips the proxy's request limits and, with `TRUST_CF_CONNECTING_IP`
on, can set its own address. The worker and chat services have the health checks above.

Web, the worker and the chat process run with a read-only root filesystem, no Linux capabilities and
`no-new-privileges`; each writes only to its `/tmp` (uploads, fontconfig) and `/app/run` (heartbeats), both tmpfs. The
chat service gets `.env` without `PROXMOX_API_TOKEN`, `AWEFUL_PROXY_TOKEN` and `EMAIL_HOST_PASSWORD`, which it never
uses, so a flaw in the code that reads Discord and Zulip messages can't reach them.

### Without Docker

Install Python 3.14 and [uv](https://docs.astral.sh/uv/), then run `uv sync --no-dev` from the repository root.
In **each terminal**, start at the repository root and load the same environment (the app doesn't load `.env`):

```bash
set -a; . ./.env; set +a
export PYTHONPATH="$PWD/web" BOT_HEARTBEAT_DIR="$PWD/run/heartbeat"
```

Prepare the database and static files, then start web:

```bash
(cd web && uv run python manage.py prepare_database && uv run python manage.py collectstatic --noinput)
(cd web && uv run gunicorn portal.wsgi:application)   # web/gunicorn.conf.py binds 0.0.0.0:8000
```

In separate terminals, after loading the environment above:

- Start the worker with `uv run python -m worker`.
- Start `uv run python -m chat` only if Discord or Zulip is configured.
- To check the worker, run `uv run python -m core.health worker`. It exits 0 while the worker's heartbeats are fresh.

WeasyPrint (scorecard PDFs) needs Pango, Cairo and GDK-Pixbuf from the system; the `Dockerfile` lists the Debian
packages.

### The reverse proxy

Put the web app behind an HTTPS reverse proxy: with `DJANGO_DEBUG=false` the session and CSRF cookies are HTTPS-only.
The proxy must:

- pass the client's `Host` header through, and set `X-Forwarded-Proto: https`, replacing any value the client sent.
  The portal builds its sign-in redirect URI from them, and Authentik refuses one that isn't
  `https://<portal host>/auth/callback/`. The host must be in `ALLOWED_HOSTS`.
- unless it is Cloudflare, set `CF-Connecting-IP` to the client's address, replacing any value the client sent, with
  `TRUST_CF_CONNECTING_IP=true` on web. Otherwise the registration form's rate limit, which is per address, counts
  every client as the proxy, so a few registrations shut registration for everyone.
- cap the request body and read it before passing it on. The largest upload the portal takes is a 50 MB set of
  screenshots (`MAX_SUBMISSION_SIZE` in `web/core/stored_files.py`), so 55 MB leaves room for the form around it. Web
  runs 4 sync gunicorn workers, each held for a whole request, so a client sending a body slowly ties one up; nginx
  buffers the whole body first and gives up on a client that stalls.

With `TRUST_CF_CONNECTING_IP` on, clients can set their own address unless the origin is reachable only through the
proxy (or Cloudflare), so make it so. With nginx:

```nginx
proxy_set_header Host $host;
proxy_set_header X-Forwarded-Proto https;
proxy_set_header CF-Connecting-IP $remote_addr;
client_max_body_size 55m;
client_body_timeout 30s;
proxy_request_buffering on;
```

The portal itself refuses (400) a request whose form fields other than files come to more than 256 KB
(`DATA_UPLOAD_MAX_MEMORY_SIZE` in `web/portal/settings.py`), and each upload past its own limit: 10 MB for a ticket
attachment or screenshot, 25 MB for a packet, 50 MB for one submission's screenshots.

## Authentik

Authentik is the only sign-in and the only source of roles. The portal needs an OAuth2/OpenID provider to sign in with,
and an API token for everything else.

### The sign-in provider

1. Create an OAuth2/OpenID provider (confidential client) and an application for it. Allow the redirect URI
   `https://<portal host>/auth/callback/` for each host the portal is reached on.
2. The portal asks for the scopes `openid profile email groups` and reads `sub`, `preferred_username`, `email` and
   `groups` from the userinfo answer. `groups` must list the user's Authentik group names: Authentik's default
   `profile` scope mapping returns them; if you replaced the default mappings, add one that does. `sub` is the
   account's key, `preferred_username` its portal username.
3. Set `AUTHENTIK_CLIENT_ID` and `AUTHENTIK_SECRET` to the provider's client ID and secret, and `AUTHENTIK_OIDC_URL` to
   `https://<authentik>/application/o/<application slug>/`. The portal builds the authorize, token, userinfo and
   end-session URLs from it (no discovery).

A user's groups are read at each sign-in and again by the worker every 5 minutes, so a group change takes effect within
5 minutes (at once on the next sign-in). A disabled Authentik account holds no permissions.

### The API token

`AUTHENTIK_TOKEN` is a token of an Authentik service account. Authentik lists only what a token may view, so a missing
view permission shows up as an empty list, not an error; run the readiness checks on the Competition page after
setting it up.

#### Authentik token permissions

Web, the worker and the chat process (which reads Discord and Zulip messages) all hold the token, so grant it no more
than the portal uses. Give the service account's role each permission below at the scope shown: a global permission
applies to every object of its kind, an object permission (the object's Permissions tab in Authentik's admin) only to
the objects named. Never give it reset password on all users, nor change on all policy bindings: a leaked token
holding them could set an Authentik admin's password, or remove the bindings that guard Authentik's own applications.
Nor change on all users, except as the team folder section below allows, an accepted risk in `THREAT_MODEL.md`.

| Object | Permission | Scope | Used for (`web/core/authentik_manager.py`) |
|---|---|---|---|
| Users | view | global | Reading every user and their groups (and, in team folder mode, their folders and attributes) for the group refresh, team accounts, team folder sign-ins and the readiness check "Usernames fixed" (`list_all_users`, `team_folder_pages`, `find_user`) |
| Users | change | object: each team account (`team01`, ...) | Enabling and disabling team accounts at a start and stop, and enabling a team's account when a packet carries its credentials (`set_user_active`); storing a linked Discord ID in the account's attributes (`update_user_discord_id`) |
| Users | reset password | object: each team account | Setting team passwords (`set_password`) |
| Groups | view | global | Reading group names (and, in team folder mode, their attributes for the readiness check "Usernames fixed") (`list_all_groups`) |
| Groups | add user | object: each team group | The readiness fix that puts a team account in its team group (`add_user_to_group`) |
| Authenticated sessions | view, delete | global | Ending a team account's sessions when its credentials are reset (`user_sessions`, `end_sessions`, `sees_any_sessions`); see below |
| Applications | view | global | Finding each controlled application by slug (`get_application_by_slug`) |
| Providers | view (`authentik_core.view_provider`) | global | Listing applications to choose controlled applications from (`list_applications`) |
| Policy bindings | view | global | Finding each controlled application's blue team binding (`app_bindings`) |
| Policy bindings | change | object: each controlled application's blue team binding | Enabling and disabling it at a start and stop (`update_binding_enabled`) |
| System settings | view (`authentik_rbac.view_system_settings`) | global | Team folder mode only: the readiness check that users can't change their usernames (`users_may_change_username`) |
| OAuth2/OpenID providers | view | object: the portal's sign-in provider | Team folder mode only: the readiness check of its subject mode (`oauth2_sub_mode`) |

Notes:

- Sessions are made at each sign-in, so no object permission can name them ahead of time: session view and delete
  stay global. The most a leaked token does with them is sign people out.
- With change only on team accounts, linking a staff member's Discord account doesn't store the Discord ID in their
  Authentik attributes (logged, and the link still works); nothing in the portal reads that attribute back.
- Grant the object permissions again for each team account, team group or controlled application added later;
  without them, a start, stop or reset fails for it.
- The readiness check "Authentik sessions visible" tests the view permission: with one account per team, it passes only
  when the token sees at least one session, so sign in to Authentik first; with several accounts per team it passes at
  once, since the portal resets no team credentials. It can't test delete.

The token can't create accounts or groups: create them in Authentik.

### Permission groups

Each role's group is its own setting, named in the table; by default it is `PORTAL_GROUP_PREFIX` plus a fixed suffix
(`web/portal/settings.py`, read by `web/core/permission_constants.py` `PERMISSION_MAP`). Create the ones you use (named
here with the default prefix):

| Group (setting) | Default | Grants |
|---|---|---|
| `PORTAL_ADMIN_GROUP` | `Portal_Admin` | Everything, including Django's admin at `/admin/` |
| `PORTAL_GOLD_GROUP` | `Portal_GoldTeam` | Gold team, and every white, orange and blue team permission: the competition and its setup, teams and their accounts, broadcasts, packets, scorecards, ticket categories |
| `PORTAL_WHITE_GROUP`, `PORTAL_WHITE_LEAD_GROUP` | `Portal_WhiteTeam`, `Portal_WhiteTeam_Lead` | White team pages (inject grading, incident reports); the lead adds the white team lead's, and needs the white team group too for the white team pages |
| `PORTAL_ORANGE_GROUP`, `PORTAL_ORANGE_LEAD_GROUP` | `Portal_OrangeTeam`, `Portal_OrangeTeam_Lead` | Orange team pages; the lead adds the orange team lead's |
| `PORTAL_RED_GROUP` | `Portal_RedTeam` | Red team findings |
| `PORTAL_TICKETING_SUPPORT_GROUP` | `Portal_Ticketing_Support` | Working tickets |
| `PORTAL_TICKETING_ADMIN_GROUP` | `Portal_Ticketing_Admin` | Ticketing support, plus ticket administration and ticket categories |
| `PORTAL_BLACK_GROUP` | `Portal_BlackTeam` | Only its Discord role |
| A team's group (below) | `TEAM_GROUP_PATTERN` | That team's blue team access: its own tickets and packets |

To use groups you already have, name each role's group directly; a name may contain spaces, and a setting left unset
or set empty keeps its default (`PORTAL_ADMIN_GROUP` included). Each role needs its own group: the portal refuses to start when two role settings name
the same one. A region whose green team works tickets and whose gold and black teams are `Gold Team` and
`Black Team`:

```
PORTAL_TICKETING_SUPPORT_GROUP="Green Team"
PORTAL_GOLD_GROUP="Gold Team"
PORTAL_BLACK_GROUP="Black Team"
```

A renamed role's default name then grants nothing. The black, white, orange, red and gold team settings also name the
groups `BLACKTEAM_ROLE_ID` and the other role settings map to Discord roles.

### Teams and team accounts

Admins and Gold Team can activate or deactivate slots under **Teams**, individually or through **Bulk Actions**.
Slots created manually in Django admin start inactive.

`prepare_database` creates teams 1 to `MAX_TEAMS` the first time. A new team's Authentik group is
`TEAM_GROUP_PATTERN` (`Portal_BlueTeam01` by default); after that each team keeps the group stored on it (editable in
Django's admin). An active team's group grants blue team access to its members.

`TEAM_ACCOUNT_PATTERN` says which Authentik accounts are a team's; `{number}` stands for the team's two-digit number.

- **One shared account per team** (the default): a pattern with no regular expression operator names the team's one
  account by exact username (`team01`, `team02`, ...). Every member of the team signs in with it, and the portal can
  reset its password (ending its sessions and Discord links) and email it in the team's packet. Put each account in
  its team's group; the readiness checks find one that isn't and offer to fix it.
- **Several accounts per team**: a pattern with a regular expression operator, such as `team{number}[a-i]`, makes a
  team's accounts the members of its group whose username fully matches it. The portal's password resets and the
  packet's credentials are off; manage passwords in Authentik.

A packet carrying a team's credentials turns its account on when it is sent, before the start; a competition start
enables each active team's accounts and opens the controlled applications, and a stop disables every team's accounts
and closes them. So each controlled application needs an enabled binding besides its blue team one (the readiness
checks fail one without), and any other application team accounts mustn't reach before the start needs a binding
that keeps them out. Create the accounts in Authentik before the event; the readiness checks list the missing ones.

### Teams without Authentik groups (team folder)

An Authentik that keeps team accounts in a user folder (the user's path) instead of team groups sets
`TEAM_ACCOUNT_PATH` to that folder, such as `blue-users`. Then an account in that folder whose username fully matches
one team's `TEAM_ACCOUNT_PATTERN` is that team's account and holds the team's group (its group in Django's admin, at
first the `TEAM_GROUP_PATTERN` name), though no such Authentik group exists. An account outside the folder, or in it
with a username matching no team (`bond007`), is on no team. Empty (the default), teams are their groups, as above.

For example, with accounts `team01a` to `team01i`, `team02a`, ... in the folder `blue-users`:

```
TEAM_ACCOUNT_PATH=blue-users
TEAM_ACCOUNT_PATTERN=team{number}[a-i]
TEAM_GROUP_PATTERN=Team-Blue-{number:02d}
```

- **Membership.** The group refresh (every 5 minutes) and each sign-in give each folder account its team's group, so
  blue team access, the team's tickets and its Discord role follow the folder. Only the folder does: both drop every
  team's group (each team's group in Django's admin and each `TEAM_GROUP_PATTERN` name) from the `groups` claim and
  from the account's Authentik groups first. A scope mapping that puts the team's group in the claim (such as
  `"groups": ["Team-Blue-" + user.username[-3:-1]]`) can stay, and grants nothing by itself.
- **Usernames can't be self-chosen (required).** A team comes from the folder plus a full username match, so a user
  who could rename their own account could move it into another team (`team03a` renamed `team07e`). Keep Authentik's
  System settings "Allow users to change username" (`default_user_change_username`) off, its default, and don't set
  the `goauthentik.io/user/can-change-username` attribute, which overrides it, on a folder account or its groups. The
  readiness check "Usernames fixed" fails when the setting is on or the token can't read it, or a folder account or
  one of its groups (with their parents) sets the attribute. It can't see a custom user settings flow: keep the
  brand's default one, or one whose username policy is the default's.
- **Portal usernames.** A scope mapping may give several accounts of a team one `preferred_username` (`team03a` and
  `team03b` both as `team03`). At each sign-in the portal looks the account up in the folder by its `uid` and, when
  found, uses its own Authentik username, so each account keeps its own portal account. This needs the provider's
  Subject mode at its default, "Based on the User's hashed ID" (`hashed_user_id`), which makes `sub` the user's `uid`;
  the readiness check "Sign-in subject mode" fails otherwise. Each web process remembers what it read of the folder
  for 60 seconds and stops reading at the page holding the account, so a burst of team sign-ins shares its reads; each
  account not in the folder (staff) costs one full listing per 60 seconds. An account not in the folder signs in with
  its claimed username and its claimed groups other than team groups. When Authentik can't be asked, only a sign-in
  whose claim names a staff role's or the admin group goes ahead (without team groups); every other one is refused
  with "Try again in a moment" (logged).
- **Start and stop.** A start enables each active team's folder accounts and a stop disables them, read from one
  listing of the folder (each row's path checked). Grant the token change on each team account again whenever the
  accounts are recreated (see the permissions table). Granting change on all users instead saves that, at the cost
  `THREAT_MODEL.md` accepts under "A team folder deployment may give the token change on all users": a leaked token
  could then edit any account, admins included.
- **Controlled applications.** In team folder mode a controlled application's blue team binding may also be to a
  policy whose name contains `blueteam`, such as an expression policy named `BlueTeam access`:

  ```python
  return request.user.path == "blue-users"
  ```

  A start enables that binding and a stop disables it, as with a group binding. Keep only one blue team binding: a
  start and stop toggle only one (a policy one before a group one), and the readiness check "App bindings configured"
  fails an app with more, naming the extra ones to remove. Authentik lets every user into an
  application with no enabled binding, and the recreated team accounts are enabled before the event, so disabling a
  lone blue team binding would open the app to everyone. Give each controlled application a second binding that isn't
  a blue team one, such as to the staff group: the readiness check fails an app without one enabled.
- **Not available:** the readiness fix that puts accounts in their team groups. Password resets and the packet's
  credentials work only with one account per team, as without the folder.

### Competition setup and broadcasts

Gold team and admins set or clear start and stop times in **Competition setup → Schedule**. Under **Team access**,
they set **People per team** (the number of Discord accounts that can link to a team) and add or remove controlled
applications one at a time. Compose announcements and messages to all or selected teams on the ops **Broadcast**
page; delivery still goes through the configured chat backends.

If the portal's web interface is unavailable, staff whose Discord account is linked to a portal admin can still use
`/competition start-competition` and `/competition stop-competition`.

### Controlled applications

The Authentik applications teams get only while the competition runs (a VPN, a remote desktop gateway) are its
controlled applications, chosen on the Competition setup page (`/ops/admin/competition/setup/`, "Team access"). Each
one needs a policy binding to a group whose name contains `blueteam` (any case), such as a group holding the team
groups, or in team folder mode to a policy whose name contains it (see the team folder above); a start enables that
binding and a stop disables it. A start is refused while the list is empty, and the readiness check "App bindings
configured" fails for an application without such a binding or without a second enabled binding (team accounts are
on before the start), and in team folder mode for one with more than one blue team binding.

## Private final school reports

To share a school's final scorecard, open **Final School Reports** on the event page after **Close Out Event**.
Gold selects the school from the saved results. Confirm independently that the school played; a score or rank
doesn't establish attendance. Imported schools use the same steps.

1. Choose **Prepare PDF Preview**, then **Download PDF Preview**. Review the exact PDF the school will get,
   including the scoring breakdown, any service corrections, and feedback. Choose **Approve PDF and Release Link** when ready.
2. Choose **Copy Private Link** and send the complete link to the verified school representative through an
   approved private channel other than email. The link works for 14 days from issuance. Anyone holding it can
   download the PDF, so keep it out of shared notes and don't use a link shortener.
3. Use **Revoke Link** to stop future downloads. To replace a link, prepare and review a new preview, then choose
   **Approve PDF and Replace Link**. The old link stops working and the new one gets its own 14 days. Tell the
   representative which report to use; neither action recalls a PDF they've already downloaded.

**For the school representative:** Open the complete link and choose **Download Final PDF**. You don't need a
Portal account. To download it again before it expires, reopen the original link. Please don't forward it.

**Before rollout:** Set `BASE_URL` to the public HTTPS Portal address, even if Gold works from an alias. Verify
that the HTTPS edge doesn't log download POST bodies. The private grant is in the link fragment, then in the POST
body; Django's error-report filtering doesn't protect edge logs. Issue and revoke audit records store IDs and PDF
digests, not the grant. Expiring a link doesn't delete the approved PDF or change the frozen scores.

## Optional integrations

Each of these is off until its settings are set; the rest of the portal works without it.

### Quotient

The Quotient scoring engine supplies the box and service lists (ticket forms, red team and incident forms, bot
autocomplete), inject titles for grading, ticket service check history, the preflight report (its latest preflight
round, queued for the ops channel 30 and 10 minutes before a scheduled start; it needs upstream Quotient PR #208 or
later), and the service scores the competition stop pulls in. Set `QUOTIENT_API_URL` and an `[[admin]]` account from
Quotient's `event.conf` as `QUOTIENT_USERNAME` and `QUOTIENT_PASSWORD`.

- Score imports take the team number from the digits in its name. Preflight still takes the Quotient ID as the
  team number, so create Quotient's teams in order for that report.
- An inject's point value comes from its title: `(10 pts)`, `(1,000 points)`.
- For staff ticket history, operators must configure the same Authentik team group in both systems. The portal
  checks that the ticket team's stored group ends in the portal team number, but does not read Quotient's OIDC
  configuration. The live `/api/teams` roster must contain exactly one name with that trailing number after
  trimming whitespace, with a valid DB ID. For example, `team09` and `Portal_BlueTeam09` together are ambiguous
  even if Quotient OIDC would prefer the exact group name. History tries the normalized check name with its
  original casing first. After an empty response it retries only a unique case-insensitive match in the current
  history summary, and only if the stored spelling is a safe URL segment. A valid summary without an eligible
  match leaves history empty; request and parse errors show it as unavailable. Quotient builds that cannot
  serialize a summary before uptime is populated can temporarily show history as unavailable on case misses.

Set up the season and event under **Seasons** first. On the event page choose **Open Event for Roster Setup** to
assign approved registrations or add schools manually without a CSV. This opens the roster, not the competition;
it does not turn public registration on or off. Opening queues Discord and Nextcloud cleanup where configured,
which can delete team channels, roles, accounts and files by team number. Preserve needed files before opening.
Wait for queued cleanup to finish before canceling, closing out, switching events, setting up new Discord
or Nextcloud resources, or starting the competition.
If the previous school list remains, use **Export CSV** on **School Information** to review the full list,
including inactive slots, before using **Clear All**. Or choose **Import schools from CSV** and **Replace**
for the next existing event.
Use **Add** to give late schools free slots in the open event without moving schools already assigned.

For a stopped event, open **Competition → Before you close out**. Review the listed saved cards (or the current
official cards when none were saved), including any assigned schools with no card. Leave valid saved cards as
they are; don't activate an inactive slot or resend scorecards to make it closable. Resolve missing original
assignments or unreadable cards with the event roster/results owner. If Close Out refuses because the cards, roster
or advisory notices changed, use **Refresh Close Out Preview** and review again before confirming.
An open event with only an older archive and no saved cards needs reconciliation; don't Cancel it.
If the competition was played without an open event, set up its actual event under the active season, but don't
open it for roster setup. Choose it as **Event played** in the Close Out panel. Verify that each score belongs to
the original school and team listed, and confirm with `schools verified`. Don't use another event as a placeholder:
Close Out only accepts an unused event for recovery, and changing the target or preview requires another review.

The new **Close Out Archive** contains the previewed result set and the close-time roster.
Match the school holding a slot at Close Out (`event_roster.json`) to its `Team Number` in `inject_grades.csv`
or `team_number` in `inject_grades.json` and `orange_checks.json`. These exports include grades for assigned
schools without an official card, but cannot say which school held a slot when an older grade was recorded.
Feedback is included only when both the grade and its feedback were approved; the preview counts an approved
grade's feedback awaiting approval without displaying the text.
Older ZIP bytes remain available as **Retained Archive** without relabeling their provenance.
Raw service scores and details for assigned slots remain in restricted database evidence, not in the
downloadable ZIP. If configured at cleanup time, Nextcloud can delete team accounts and files;
preserve required files separately first.

Without Quotient, inject grading says Quotient is unavailable, box lists stay empty, no preflight report is queued, the
stop's score sync step fails (the stop still completes), and the worker logs the failed sync once and retries it every
15 minutes.

Database setup installs the default scoring weights and raw maximums if there is no saved scoring setup.
Service scores and the inject maximum can sync without a Gold member first visiting **Scoring setup**.
Before grading, verify the inject maximum. To refresh it, select **Sync Now** under
**Competition setup → Scoring engine (Quotient)**. If no maximum can be derived, the previous value stays.

A service sync publishes the team scores, service detail and scaling maximum in one transaction. The maximum
is the sum of each service's highest reported `max_points` among active portal teams. An export with actual
checks reporting zero possible points sets the maximum to zero. No checks is not zero. Missing maxima,
ambiguous identities, inconsistent totals or a previously scored active team or service disappearing hold the
**whole previous snapshot**. A team not previously scored need not have run checks, and inactive slots do not
set the maximum. Gold sees the reason under **Scoring setup → Sync Service Scores**. Correct the source
and sync again; an access stop that reports a score sync failure did not publish final scores.

Close Out keeps the portal's side of an event in its archive (Download Close Out Archive on the event's page): every
export, plus each ticket's comments (its Discord thread or Zulip topic as the portal recorded it), its history, and
each attachment's name, size and SHA-256 (not the file). Quotient's inject submissions and the divisor's log (the
source addresses the runners used) stay on the scoring host, where the next event's containers replace the log. Copy
`web/quotient/archive_scoring_host.py` there and run it once the event is over, before recreating its containers:

```bash
python3 archive_scoring_host.py archive <event's Compose directory> <archive directory>
python3 archive_scoring_host.py verify <archive directory>/<event>-scoring-host-<time>.tar.gz
```

It writes a tarball of the submissions, the log and a manifest of each file's SHA-256, with a `.sha256` beside it,
both readable only by you. It never replaces a file (it names them by hard link, so the archive directory's
filesystem must support hard links), and it leaves out any symlink under `submissions/`, listing it instead. Run
`verify` again on the copy wherever you keep it.

### Proxmox

With Proxmox, staff reset a box from a ticket in the box reset category (`BOX_RESET_CATEGORY_ID`, the seeded "Box
Reset / Scrub"): the VM is rolled back to a snapshot (`PROXMOX_DEFAULT_SNAPSHOT` is offered first) and started, and the
ticket is resolved. The Quotient sync also adds the team VMs Quotient doesn't score (routers, firewalls) to the box
lists.

- `PROXMOX_API_URL` is one host or several, comma-separated: a request moves on to the next host when one refuses the
  connection, and a GET also when one times out or answers 502, 503 or 504. `PROXMOX_API_TOKEN` is
  `user@realm!tokenid=secret`.
- The team VMs follow one layout (`web/core/proxmox.py`): team N's VMs are in the pool `blue-team-NN`, with VMIDs from
  `10000 + N*100` to `10000 + N*100 + 99`, named `teamNN-<host>`. Tags aren't used.
- The token reads pools, lists, rolls back and starts VMs, and reads task status. Proxmox's documentation names the
  privileges for those calls (Pool.Audit, VM.Audit, VM.Snapshot.Rollback, VM.PowerMgmt, Sys.Audit). A
  privilege-separated token holds only what both it and its user hold, so grant them to the user and the token.
- `PROXMOX_CA_FILE` trusts the cluster's own CA; `PROXMOX_VERIFY_SSL=false` turns verification off. Every host in
  `PROXMOX_API_URL` must be https.

Without Proxmox, a box reset ticket says Proxmox isn't configured and is resolved by hand.

### aweful-proxy

Each Quotient metadata sync posts the team network layout it reads from Quotient (team count, address masks, the team
DNS server and domain) to `AWEFUL_PROXY_URL/config`, with `AWEFUL_PROXY_TOKEN` as a Bearer token when set. A failed
post is only logged. Without `AWEFUL_PROXY_URL` nothing is posted. With a token the URL must be https, unless the proxy
is reached over a network nobody else can read (an in-cluster Service) and `ALLOW_HTTP_URLS` names
`AWEFUL_PROXY_URL`.

### Nextcloud

The worker gives each team a Nextcloud account through the `user_oidc` app, so team members sign in to Nextcloud
through Authentik. The account's name is the team's account username (`team01`; with several accounts per team,
`teamNN`).

- A competition start makes the active teams' accounts; opening an event remakes them; Close Out and the Discord
  `/competition cleanup-competition` delete them with their files; handing a team to a new school remakes its account.
- Set `NEXTCLOUD_URL`, a Nextcloud admin as `NEXTCLOUD_USERNAME` and `NEXTCLOUD_PASSWORD`, and
  `NEXTCLOUD_OIDC_PROVIDER_ID` to the numeric id of the Authentik provider in `user_oidc`.

It runs in the worker, so it works with or without a chat backend. Without the three settings the Nextcloud steps are
skipped.

### Email

Packets use `DEFAULT_FROM_EMAIL` and, when set, `DEFAULT_REPLY_TO_EMAIL`. The packet backend is SMTP unless
`EMAIL_BACKEND` selects another. The console backend prints packet contents, including team passwords: use it
only with synthetic data.

On the Packets page, **Distribute** releases a draft for the open event once at least one active team is on the
school list. The packet stays **Released** even if some emails fail. **Complete Distribution** adds missing
eligible teams for the open event and sends only emails that haven't been attempted or are known not to have gone
out. Check rows marked **Check delivery** with the relay before using **Resend**. A recorded acceptance means
the mail backend accepted the submission, not that it reached the team's inbox. Web-only packets get download
records without sending email.

Before upgrading or rolling back the packet sender, block POSTs to `/packets/<id>/action/` and
`/packets/<id>/resend/<team_id>/`, and freeze school-list edits, team renumbering and event changes. Let all
in-flight packet work finish, including detached sends: closing the page or blocking new requests does not stop
them. Stop the old web replicas before migrating and starting their replacements; do not run sender versions
that disagree on packet status at the same time.

Packet migration `0011` records ambiguous legacy submissions as **Check delivery** without replaying them.
Roll back the application only. Leave `0011` applied so a refused resend cannot erase an older acceptance
with no recorded time. Reopen packet actions only when every web replica understands this state.
If rolling back to a sender that
predates `0011`, keep packet actions blocked for the entire rollback; do not reset an unconfirmed row to pending
or failed to make it usable by the older sender. Check unresolved sends against the relay.

Scorecard delivery runs in the **worker**, not in the browser request. Give the worker the SMTP settings, sender
address and network access required by the relay. The relay must support SMTP AUTH, even on loopback: set
`EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD` on the worker. If the relay restricts senders by IP, check the
worker's egress.

#### Scorecard delivery

Gold can queue eligible scorecards and resume paused deliveries from Scorecard Delivery. Upgrading does not queue
new mail or resume paused deliveries; already queued mail can still go out. The old `SCORECARD_DELIVERY_ENABLED=false`
setting no longer blocks submissions.

The sender checklist below applies only to schema-compatible versions. Draining mail alone does not make a
rollback safe. After registration migration 0021, older workers can still try to write the removed school
verification flag at Start. See also [Upgrading Orange grading](#upgrading-orange-grading).

Before mixing compatible sender versions or rolling back a compatible worker:

1. Block all scorecard POSTs under `/scoring/`: `email-scorecards/send/`, `email-scorecards/resume/`,
   `team/<number>/scorecard/email/` and its `address/` and retired `send/` actions, and the retired
   `team/<number>/school/<school_id>/scorecard/email/send/`. Drain requests the old web replicas already accepted,
   then let any detached sends finish; closing a browser tab does not cancel a send. Drain or resolve outstanding
   jobs before stopping the worker. Check uncertain outcomes against the relay instead of retrying the batch.
2. Apply migrations and replace the worker without overlap (one replica, `Recreate`). Starting a second worker
   while the first is submitting mail can mark its in-flight attempts unknown.
3. Verify only the intended web replicas and worker are ready before reopening the routes. Gold should open a
   fresh page before submitting.

Scorecards require SMTP; non-loopback relays require certificate-verified TLS. The worker uses its configured
`DEFAULT_FROM_EMAIL`. `SCORECARD_SEND_CONCURRENCY` limits parallel team jobs (default 3).

A school CSV **Replace** activates the imported team numbers and deactivates the unused ones. Review the numbers
listed in the preview before confirming. **Add schools** leaves other teams alone.

Before the first Start of an open event, assign a school to at least one active team slot. Assign schools to any
remaining active slots or deactivate them. Start locks the event's assignments; Stop does not unlock them.
For the first roster-lock upgrade, drain the old web, worker and chat
processes before migrating. The migration locks any already-open event, even in setup. Finish roster edits first;
reconcile scored slots with no assigned school on the previous release. Resume writes and scheduled Starts only
with roster-aware processes.

Do not reuse a team number with scores or Orange grading in progress. For scores without a school, check the
original roster. Only if the roster is editable and the slot has no tickets or incident reports can you assign
its original school in School Info. Add schools and automatic assignment skip slots with scoring work.
After a school change, reload the grading page or repeat an interrupted sync after verifying the assignments.

Before upgrading an open event, stop roster and score changes, Close Out and mail while replacing processes.
Drain the old web, worker and chat processes. If upgrading from before registration migration 0020, stop at
0020 before starting the new web process, whose entrypoint applies all pending migrations. With the new
image in Compose, run `docker compose run --rm --entrypoint python web manage.py migrate registration 0020`;
from a configured checkout, run `python web/manage.py migrate registration 0020`. Before continuing to 0021,
compare flagged slots (`needs_score_review`) against the original roster and grading records. A roster
locked at upgrade records the assignment then, not who earned earlier scores. Resolve differences before
proceeding. Migration 0021
removes the flag and clears reusable bulk copies for flagged assignments on the open event. Queued and previous
attempts keep their original copies. Live cards use the locked school assignments.

When closing live results without a locked roster, verify that the scores and feedback belong to the school
shown for each team number. Type **schools verified** only after checking the grading records and roster.
If they disagree, do not close out. Reconcile the records first.

On an open event with a locked roster, **Send Scorecards** queues eligible school contacts without an attempt or
earlier delivery receipt. It skips edited addresses. An address may receive another copy if earlier mail went unrecorded.
Bulk delivery reuses the stored copy for that school and team slot, if present. New captures use saved school results if any exist;
otherwise they use ranked live standings for eligible slots.
Edit the email fields in a team's row and save without sending, or use **Send** or **Resend** to save the addresses
and send the current card to every filled email field (up to ten), including earlier recipients.
Close Out prevents new sends. Queued jobs can finish and Gold can still resume paused attempts.

On **Scorecard Delivery**, unresolved or paused requests can take priority over newer activity for the same
mailbox. Address totals cover only enabled addresses on the current roster, not inactive addresses or historical rows.
Editing an address affects only scorecard delivery.
**Accepted** means the relay acknowledged the message,
not that it arrived in an inbox. If a send is interrupted after submission may have started, check the relay's
records before reconciling it. Match the Message-ID when available; if the outcome is unclear, leave it unknown.
Do not resend an entire event to recover one uncertain address.
Finish and Close Out count earlier delivery receipts for the same event, school, slot and current address.
An unsuccessful or canceled resend doesn't erase earlier delivery. A receipt doesn't identify the version
sent or resolve an uncertain or unfinished submission.
Earlier bulk totals remain in the audit log but no longer count toward Finish or the Close Out preview.
If an open event has only bulk totals, pause bulk sends and reconcile against the relay before upgrading.
Gold can settle existing attempts, not import earlier mail. For a verified delivery, a trusted deployment
operator can use a reviewed data migration. Reuse or create the event's `ScorecardDispatch` (mark a new one
`legacy=True`), the original school's `ScorecardDelivery` for that team and number, and the `ScorecardRecipient`
for that exact SMTP destination (`scorecard_address_key`). Preserve existing contacts and recipient flags.
Create a missing recipient only for a current roster default, with `enabled=True` and `bulk_eligible=True`.
If no recipient matches, keep the evidence separately until the address returns and reconcile it before
sending. Don't create a disabled row: it would suppress even a returning roster default.
Don't create attempts or queue mail. Only for a matching recipient, record `legacy_scorecard_delivered`
in the audit log with its ID as the `scorecard_recipient` target and the numeric event ID in `details.event`. Keep the
source and message digests for audit. Verify the result in Scorecard Delivery. Leave uncertain addresses unknown.

An explicit authentication refusal pauses new submissions for that event; work already submitted may still
finish. Fix the worker or relay configuration before resuming.
If a paused destination is no longer correct, cancel that paused attempt before resuming eligible deliveries.

### Error alerts

`DISCORD_ERROR_WEBHOOK_URL`, a Discord channel webhook (https only), gets an alert for each server error and each
error the portal logs to `wccomps.errors`; a repeat within 10 minutes, or more than 5 in a minute, is held back and
counted in the next alert. It works without the Discord bot.

## Chat

The chat backends are Discord and Zulip; run either, both, or neither (then tickets live in the portal only, and no
chat notices are queued). A backend is configured by its settings, and web and the worker need the same chat settings
as the chat process: the process that queues a notice writes one task row per backend configured there, and the chat
process consumes its backends' rows. Rows for a backend no chat process runs wait in the queue.

When both run, each ticket comment reaches both: a comment made in the portal is posted to the Discord thread and the
Zulip topic, and one made in Discord or Zulip is saved on the ticket and posted to the other. Edits and deletes are
not mirrored between them: an edit or delete in one updates the portal's comment, and the other system's copy keeps
its original text. Files posted in one are stored on the ticket and not re-posted to the other.

### Discord

1. Create a Discord application with a bot, and turn on its privileged intents **Server Members** and **Message
   Content**. Set `DISCORD_BOT_TOKEN` to its token.
2. Invite it to the competition server (`DISCORD_GUILD_ID`) and the volunteer server (`VOLUNTEER_GUILD_ID`), where
   staff only `/link`. Both are required; with one server, set `VOLUNTEER_GUILD_ID` to the `DISCORD_GUILD_ID` value.
   Give the bot **Administrator**: the team categories it creates deny @everyone, which takes away the bot's own access
   without it, and Discord refuses a channel permission the bot sets but doesn't hold itself. Its role must be above
   every role it assigns. Broadcasts ping the blue team role, which needs that role mentionable or the bot's Mention
   All Roles permission (Administrator includes it).
3. Create the roles and channels in [Discord settings](#discord-settings) and set their IDs (Developer Mode,
   right-click, Copy ID). An ID at 0 turns off what needs it; at startup the bot logs the required ones still at 0 and
   posts them to the ops log channel, and the readiness checks list them.

Members run `/link` and confirm the Discord and portal accounts shown before receiving roles. Relinking may reuse
an existing Authentik session. If the account or team is wrong, choose **Switch account**. If Authentik refuses
that request, open the original link from Discord in a private window and sign in with the intended account.
A team member also gets the team's role (`Team NN`) and
category (`team NN`, with `teamNN-chat` and `teamNN-voice`), which the bot creates. Besides the white and orange team
roles, these roles see every team category when they exist, found by name: `<ORG_SHORT_NAME> Observers` (read only),
`Orange Team Guest`, `Black Team Guest`, `<ORG_SHORT_NAME> Room Judge` (read only), `<ORG_SHORT_NAME> Operations Team`,
and `DISCORD_SERVER_OWNER_ROLE` when set.

### Zulip

1. Create a bot in the Zulip realm and set `ZULIP_SITE` (https only), `ZULIP_BOT_EMAIL` and `ZULIP_API_KEY`.
2. Create the streams in [Zulip settings](#zulip-settings) (one per team, each team's broadcast stream when
   `ZULIP_TEAM_BROADCAST_STREAM` is set, staff tickets when `ZULIP_STAFF_STREAM` is set, announcements and ops) and
   subscribe the bot to all of them: Zulip delivers the bot only the streams it is subscribed to. A notice for a
   missing stream fails, and the ops stream is told to create it.
3. Let the bot see members' email addresses, which it looks up for each reply. A member's email visibility (a personal
   setting; the realm sets its default for new users) must include the bot: members, or admins with an admin bot.
   Everyone isn't needed.

Each ticket gets a topic in its team's stream (`ZULIP_TEAM_STREAM`), named by its number and title, and a notice in the
staff stream; a new ticket mentions the user groups `ZULIP_TEAM_MENTION` and `ZULIP_STAFF_MENTION` when set. With
`ZULIP_STAFF_STREAM` empty there is no separate staff notice: the new ticket's post in its team's stream, mentioning
`ZULIP_STAFF_MENTION`, is the only one. Broadcasts go to the announcements stream, or to each team's broadcast stream
and topic (`ZULIP_TEAM_BROADCAST_STREAM`, by default the team's stream, and `ZULIP_TEAM_BROADCAST_TOPIC`, by default
`announcements`); a region that keeps team chat apart from tickets might set `Team {number:02d} Chat` and
`automation-messages`. Ops notices and competition status go to the ops stream. The runner long-polls Zulip, so it
needs no public address.

A message in a ticket's topic becomes a comment, and its uploads (up to 10) are stored on the ticket, only when the
sender's Zulip account email (step 3) matches, ignoring case, exactly one portal account that may write to the ticket:
staff, or a member of the ticket's team. A portal account exists from its first sign-in, with the email Authentik
gives it, so members sign in to the portal once and keep the same email in Zulip and Authentik. With one shared
account per team, that is the shared account's email, so only a member using it in Zulip can reply there; the others
reply in the portal. Anyone else is told so in the topic and nothing is saved. Tickets are opened in the portal (or
Discord), not in Zulip.

The portal trusts the realm for this (`THREAT_MODEL.md`, accepted risks): the realm must not let anyone take an email
address they don't own, and the bot sees every message in the streams it is subscribed to.

## Ticket categories

Ticketing migration 0009 seeds six categories: Service Scoring Validation, Box Reset / Scrub (the Proxmox box reset),
Scoring Service Check, Black Team Phone Consultation, Black Team Hands-on Consultation, and Other / General Issue, each
with its point cost and required fields. Edit, add or delete them at `/ops/admin/categories/` (gold team or ticketing
admin). If you replace Box Reset / Scrub, point `BOX_RESET_CATEGORY_ID` at the new category's ID.

## Service scoring corrections

For an approved ruling after a competition stops, an operator with deployment shell access can record separate
raw service and SLA credits without replacing Quotient's check history. Keep the approved CSV private. Its exact
header is `team_id,check_points_delta,sla_points_restored,net_points_delta`. Include one row per scored team on
the service, sorted by unique positive **Quotient ID**. Only service and net may be negative. Use at most
nine digits per integer, with no padding, leading plus, or negative zero. Use LF line endings, including
a final LF, and no BOM. Net must equal the service delta plus the SLA credit; it is never applied separately.

Run `manage.py service_correction verify --event EVENT --service SERVICE --ruling SLUG --manifest PATH
--manifest-sha256 APPROVED_SHA` with the independently approved digest. It reads the live Quotient export,
resolves each ID using the scored team's name and the event's portal team assignment, and checks the current
portal import. Keep its baseline digest with the decision record. Run `apply` with the same arguments plus
`--baseline-sha256 BASELINE_SHA --actor OPERATOR --expect-composite POINTS`; add `--require-unchanged-ranks`
when the ruling calls for it. A failed score or rank check rolls back the entire application.
Use `--full-void` on both `verify` and `apply` to require exact removal of each team's earned service
points and restoration of its entire SLA deduction. A full void offsets the raw service points **before**
scaling, so a later change in the service multiplier cannot turn the void into a gain or loss. An ordinary
credit stays at the multiplier recorded at application, even if its amount happens to cancel the original score.
Use `--expect-service-max MAX` on `apply` to require the existing denominator. Neither flag rewrites check history.

One batch can be active per event; an identical application is a no-op. Batches created before the mode was
recorded remain unclassified. If a proposed service sync would value their nonzero service credit at a different
multiplier, it holds the whole import. Do not infer intent from the amounts: reconcile the original ruling
and use audited revocation and an explicitly classified application if needed. A detected correction source
conflict rolls back the import and blocks Close Out until a matching sync or audited revocation. To revoke
before Close Out, pass the event, service, ruling, manifest digest and revoking operator, without the manifest
path. Frozen scorecards show the credit and unadjusted service detail; the close-out ZIP's final scores export
carries the two credit columns.

## Settings reference

Every setting, with its default when unset and its meaning. `.env.example` has the same groups.

### Required

| Setting | Default | Meaning |
|---|---|---|
| `ORG_NAME` | empty (refused) | Your organization's name; signs packet emails |
| `ORG_SHORT_NAME` | empty (refused) | Short name; heads email subjects and scorecards, and starts the Observers, Room Judge and Operations Team role names |
| `AUTHENTIK_URL` | empty (refused) | Authentik's address, for the API; https |
| `DEFAULT_FROM_EMAIL` | empty (refused) | From address of packet and scorecard emails |
| `DJANGO_SECRET_KEY` | random per process (the servers refuse) | Signs sessions, CSRF tokens and OAuth state; keep it fixed. At least 50 characters with 5 or more distinct ones |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Host names the portal answers to, comma-separated |
| `BASE_URL` | `http://localhost:5000` | The portal's public address, for links in chat and email; an https one is CSRF's trusted origin |
| `AUTHENTIK_OIDC_URL` | `AUTHENTIK_URL/application/o/discord-bot/` | The sign-in provider's OpenID base; https |
| `AUTHENTIK_CLIENT_ID` | none (sign-in answers "OAuth is not configured") | The provider's client ID |
| `AUTHENTIK_SECRET` | none (sign-in fails at the token exchange) | The provider's client secret |
| `AUTHENTIK_TOKEN` | empty | The API token |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | `localhost`, `5432`, `wccomps`, `wccomps`, `wccomps` | Postgres. Compose sets `DB_HOST` and `DB_PORT` itself and creates the database with the other three; its Postgres refuses to start while `DB_PASSWORD` is empty |

### Optional

| Setting | Default | Meaning |
|---|---|---|
| `DJANGO_DEBUG` | `false` | `true` only on a developer's machine; it also lets the cookies go over plain HTTP |
| `TRUST_CF_CONNECTING_IP` | `false` | `true` when every request reaches web through Cloudflare, or a proxy that sets `CF-Connecting-IP` to the client's address ([The reverse proxy](#the-reverse-proxy)), so the registration rate limit and the app's access log use the client address |
| `WEB_PORT` | `127.0.0.1:8000` | Where Compose publishes the web app: localhost only; `8000` publishes it on every interface |
| `PORTAL_TAG` | `main` | Image tag Compose runs; a `sha-<commit>` tag pins one build |
| `GUNICORN_WORKERS` | `4` | Gunicorn workers; each holds a database connection, plus one per thread while packets are emailed, so keep workers times web replicas well under Postgres `max_connections` (120 in Compose) |
| `EMAIL_BACKEND` | `django.core.mail.backends.smtp.EmailBackend` | Django email backend |
| `EMAIL_HOST`, `EMAIL_PORT` | `localhost`, `587` | SMTP server |
| `EMAIL_USE_TLS`, `EMAIL_USE_SSL` | `true`, `false` | SMTP encryption: STARTTLS, or TLS from the start |
| `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` | empty | SMTP login |
| `DEFAULT_REPLY_TO_EMAIL` | empty (none) | Reply-To of packet emails |
| `SERVER_EMAIL` | `DEFAULT_FROM_EMAIL` | Django's error mail sender; the portal sets no `ADMINS`, so Django sends none |
| `QUOTIENT_API_URL`, `QUOTIENT_USERNAME`, `QUOTIENT_PASSWORD` | empty (off) | Quotient; the URL must be https |
| `PROXMOX_API_URL`, `PROXMOX_API_TOKEN` | empty (off) | Proxmox hosts (each https) and token |
| `PROXMOX_CA_FILE` | empty (system CAs) | CA file for the Proxmox hosts |
| `PROXMOX_VERIFY_SSL` | `true` | Verify the Proxmox certificate |
| `PROXMOX_DEFAULT_SNAPSHOT` | `clean` | Snapshot a box reset offers first |
| `BOX_RESET_CATEGORY_ID` | `2` | The ticket category with the box reset |
| `AWEFUL_PROXY_URL`, `AWEFUL_PROXY_TOKEN` | empty (off) | aweful-proxy; with a token, the URL must be https |
| `ALLOW_HTTP_URLS` | empty (all https) | Service URL settings, comma-separated, allowed to be plain http: only for a service on a network nobody else can read, such as `AWEFUL_PROXY_URL` at an in-cluster address |
| `NEXTCLOUD_URL`, `NEXTCLOUD_USERNAME`, `NEXTCLOUD_PASSWORD` | empty (off) | Nextcloud and its admin login; the URL must be https |
| `NEXTCLOUD_OIDC_PROVIDER_ID` | `1` | The Authentik provider's id in Nextcloud's `user_oidc` app |
| `HTTPX_DEFAULT_TIMEOUT` | `10` | Seconds for outside calls: Authentik, Proxmox, Nextcloud, aweful-proxy, Zulip, the Quotient login |
| `DISCORD_WEBHOOK_TIMEOUT` | `5` | Seconds for the error alert post |
| `DISCORD_ERROR_WEBHOOK_URL` | empty (off) | Discord webhook for error alerts; must be https |
| `BOT_HEARTBEAT_DIR` | `/app/run/heartbeat` (the image creates it) | Where the worker and chat write the heartbeats `core.health` reads; for a plain run, set it to a writable directory |

### Discord settings

Roles sync automatically in the competition server. Gold team and admins can use **Sync Roles** in the portal to
preview Discord role changes without applying them, or run a sync on demand.

An ID at `0` turns off what needs it.

| Setting | Default | Meaning |
|---|---|---|
| `DISCORD_BOT_TOKEN` | empty (Discord off) | The bot's token; any value configures Discord |
| `DISCORD_GUILD_ID` | `0` | Competition server, where roles are synced |
| `VOLUNTEER_GUILD_ID` | `0` | Volunteer server, where staff only `/link`; required, so with one server set it to the `DISCORD_GUILD_ID` value |
| `DISCORD_LOG_CHANNEL_ID` | `0` | Ops log: role sync summaries, failed tasks, admin command audits, competition notices |
| `DISCORD_TICKET_QUEUE_CHANNEL_ID` | `0` | Staff ticket dashboard, one message updated within 10 seconds of a ticket change |
| `DISCORD_ANNOUNCEMENT_CHANNEL_ID` | `0` | Broadcasts to the announcements target, pinging the blue team role |
| `DISCORD_WELCOME_CHANNEL_ID` | `0` (no panel) | The ticket panel (a Create Ticket button) |
| `DISCORD_LINK_CHANNEL_ID` | `0` (no panel) | The Link Account panel; other messages posted there are deleted and answered with a link by DM |
| `BLUETEAM_ROLE_ID` | `0` | Every linked team member's role |
| `BLACKTEAM_ROLE_ID`, `WHITETEAM_ROLE_ID`, `ORANGETEAM_ROLE_ID`, `REDTEAM_ROLE_ID`, `GOLDTEAM_ROLE_ID` | `0` | The role each of the black, white, orange, red and gold team groups grants |
| `DISCORD_SERVER_OWNER_ROLE` | empty (none) | Name of a role that may talk in every team category |
| `SYNC_COMMANDS` | off (the bot syncs its slash commands when they change) | `true` forces a sync at every start |

### Zulip settings

| Setting | Default | Meaning |
|---|---|---|
| `ZULIP_SITE`, `ZULIP_BOT_EMAIL`, `ZULIP_API_KEY` | empty (Zulip off) | The realm (https) and the bot's email and API key; all three configure Zulip |
| `ZULIP_TEAM_STREAM` | `team{number:02d}` | Each team's stream, a pattern using `{number}`; tickets live here |
| `ZULIP_TEAM_BROADCAST_STREAM` | empty (`ZULIP_TEAM_STREAM`) | Each team's stream for broadcasts to teams (all teams or a range), a pattern using `{number}`; the portal refuses to start unless it gives every team from 1 to `MAX_TEAMS` its own stream, none another team's `ZULIP_TEAM_STREAM` |
| `ZULIP_TEAM_BROADCAST_TOPIC` | `announcements` | The topic of a broadcast to teams; may use `{number}`, and no other `{}` field; empty keeps the default |
| `ZULIP_STAFF_STREAM` | `tickets` | New ticket notices for staff; empty sends none (the team stream's post is the only one) |
| `ZULIP_ANNOUNCEMENTS_STREAM` | `announcements` | Broadcasts to the announcements target |
| `ZULIP_OPS_STREAM`, `ZULIP_OPS_TOPIC` | `ops`, `ops` | Ops notices and competition status |
| `ZULIP_TEAM_MENTION` | empty (none) | User group a new ticket mentions in its team's stream, a pattern using `{number}` such as `Team {number:02d}` |
| `ZULIP_STAFF_MENTION` | empty (none) | Staff user group a new ticket mentions |

### Region names

| Setting | Default | Meaning |
|---|---|---|
| `SITE_NAME` | `<ORG_SHORT_NAME> Portal` | Page titles |
| `PORTAL_GROUP_PREFIX` | `Portal_` | Start of every role group's default name |
| `PORTAL_ADMIN_GROUP` | `PORTAL_GROUP_PREFIX` plus `Admin` | The admin group |
| `PORTAL_GOLD_GROUP`, `PORTAL_WHITE_GROUP`, `PORTAL_WHITE_LEAD_GROUP`, `PORTAL_ORANGE_GROUP`, `PORTAL_ORANGE_LEAD_GROUP`, `PORTAL_RED_GROUP`, `PORTAL_BLACK_GROUP`, `PORTAL_TICKETING_ADMIN_GROUP`, `PORTAL_TICKETING_SUPPORT_GROUP` | `PORTAL_GROUP_PREFIX` plus `GoldTeam`, `WhiteTeam`, `WhiteTeam_Lead`, `OrangeTeam`, `OrangeTeam_Lead`, `RedTeam`, `BlackTeam`, `Ticketing_Admin`, `Ticketing_Support` | Each role's group; see "Permission groups" |
| `TEAM_GROUP_PATTERN` | `PORTAL_GROUP_PREFIX` plus `BlueTeam{number:02d}` | A new team's Authentik group; must use `{number}` |
| `TEAM_ACCOUNT_PATTERN` | `team{number}` | A team's Authentik accounts; must contain `{number}` |
| `TEAM_ACCOUNT_PATH` | empty (team groups) | The Authentik user folder holding team accounts, for an Authentik with no team groups; see "Teams without Authentik groups (team folder)" |
| `MAX_TEAMS` | `50` | Highest team number |

Changing a group, team account or team cap setting changes who holds which permission, and which accounts a start,
stop or reset touches.
