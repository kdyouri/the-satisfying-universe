# Owner tasks and handoffs

## Connect and validate TikTok — 2026-12-16 → 2026-12-18 — DONE (Buffer public, API private)

**Déroulé final.** TikTok a refusé la production approval pour l'app personnelle
(note de review : « Applications intended strictly for personal, testing, or internal
company use are not eligible for production approval »). Le pivot opérationnel est
**Buffer** (partenaire audité, plan gratuit) pour la publication publique :
le studio téléverse l'asset vidéo via tus (uploads.buffer.com, une requête ≤ 100 Mo)
puis `createPost` GraphQL avec `mode: customScheduled` (+3 minutes) — durable,
réconcilié, idempotent. La publication **privée** (`SELF_ONLY`) continue par l'API
officielle pour les cibles privées. Routage par visibilité dans le workflow :
public → Buffer, privé → API ; aucun doublon sur le compte.

**Validé en production le 2026-12-18** : job 97ecf6bd (vidéo publique YouTube)
publié publiquement sur TikTok via Buffer (`buffer_id 6b2543e4…`, reconcile
`sent`, statut `processed_public`). Le worker et l'API disposent du routage.
Résultat : chaque vidéo programmée (12:00/20:00) part automatiquement sur
YouTube **et** TikTok en public, sans intervention.

**Reste à surveiller (facultatif)** : le churn qualité (2 corrections payantes
certaines nuits consomment le plafond journalier) — analyser les rejets pour
réduire les dépenses. Le post privé du job de test TikTok reste basculable
manuellement en public depuis l'application si souhaité.
Remaining owner steps:

1. ~~Portail développeur : app créée, sandbox créée~~ Reste : compléter le formulaire
   (description ≤120 chars, catégorie Photo & Video, vérification du domaine
   `technoinno.live` par DNS TXT, URL web `https://studio.technoinno.live`), demander
   le scope `video.publish` (+ `video.upload` seulement si le repli brouillon inbox
   est voulu) et ajouter le compte TikTok privé de test au sandbox.
2. ~~`.env` (local + VPS) : clés copiées, `TIKTOK_HANDLE=@technoinno`, drapeaux `false`~~ fait (2026-12-16).

### Scopes — decided 2026-12-16 (portal forces all three)

The portal adds scopes from product options and they cannot be unchecked: Login Kit
always adds `user.info.basic`, Content Posting API always adds `video.upload`, and
`video.publish` follows from the "Direct Post" option (which TechnoInno uses — keep it
checked). Every selected scope must therefore be demonstrated in the demo video, so
the studio now implements all three: user info display (name + avatar at connection,
stored encrypted), Direct Post (`video.publish`), and inbox drafts (`video.upload`,
`POST /v2/post/publish/inbox/video/init/`, per-job mode via
`POST /api/tiktok/jobs/{id}` with `"mode": "inbox"`).

Submission text for "Required information for app submission" (985 chars, full copy in
ignored `.runtime/tiktok-submission.txt`):
3. ~~In the control room: "Connect TikTok"~~ **DONE 2026-12-16**: the owner connected
   the account after adding it to the sandbox members (private account); the studio
   shows `Connected: technoinno0` with the account display name and avatar, and
   `/api/tiktok/status` reports `direct_post_available: true`. Two integration defects
   were found and fixed live: the studio CSP blocked the OAuth redirect target
   (`form-action` now includes `https://www.tiktok.com`) and the token response scope
   list is comma-separated. Then create one production job and let it publish to
   YouTube; TikTok follows with a private `SELF_ONLY` post once the flag is true. The
   owner can also send any job's video as an inbox draft via the per-job endpoint.
4. ~~Record the sandbox demo video~~ **READY 2026-12-17**: the demo was produced
   autonomously with a scripted Chromium pass (scripts/record_tiktok_demo.py, phase1
   studio flow + phase5 epilogue, assembled to a 60-second 0.4 MB MP4 at
   `generated/tiktok-demo/tiktok-demo.mp4`). The control room and the TikTok
   confirmation screen now present in English for the reviewers (owner emails stay
   French). The demo shows: sign-in, the connected account with avatar, the
   pre-post confirmation screen (caption, privacy selector, toggles), the publish
   action and the completed private post state, with studio.technoinno.live visible.
   Then submit the app for review. Public posting (`PUBLIC_TO_EVERYONE`) stays
   off until TikTok approves.

## Deploy the trend-scout content engine — 2026-12-02 — DONE

On the VPS (/opt/technoinno): full md5 diff showed exactly 10 divergent/new files and
29 identical ones (no drift). Backups `.bak-20261202` for the seven replaced files
(tsu/categories.py, config.py, models.py, jobs.py, worker.py, api.py, admin.html), scp
of those plus the three new files (tsu/content_pool.py, tsu/trend_scout.py,
migrations/versions/9c4a2f6e8b31_trend_reports_and_candidates.py), images rebuilt
(api/worker/beat/migrate), `up -d` applied `alembic upgrade head` (revision 9c4a2f6e8b31;
trend_reports and trend_candidates exist). `YOUTUBE_DATA_API_KEY` was already in `.env`
(0600). Verified live in containers: the api Settings object reports the key present,
the category pool loads the seven seeded categories (including satisfying_cleaning and
garden_cuts), and the beat schedule includes weekly-trend-scout. The scout runs
Mondays (bootstrap on the first day with no stored weights) and reserves at most
0.05 USD per week under standard budget governance.

## Update the VPS creative model — 2026-11-27 — DONE

Completed with the owner over SSH (key already installed). On the VPS
(/opt/technoinno): `.env` CREATIVE_MODEL line updated in place (backup
`.env.bak-20261127`), the three changed code files (tsu/pilot.py, tsu/workflow.py,
tsu/openrouter.py) were scp'd after a full diff showed no other divergence (backups
`.bak-20261127`), the image was rebuilt and api/worker/beat recreated (worker/beat run
under the compose `production` profile). Verified live in containers: settings match
MODELS, guard passes; authenticated OpenRouter catalogue preflight for the creative
model passed (no retirement date, structured outputs, pricing 0.75/3.75 per million
tokens inside the 0.825/4.125 limits). First proof is the next scheduled video at
12:00/20:00 Africa/Casablanca.

Same procedure the same day for the second change: tsu/native_production.py,
tsu/native_profile.py and tsu/media.py scp'd (backups `.bak-20261127-2`), api/worker
and then beat rebuilt and recreated, all three verified on profile `native_audio_v6`
with `loudness_leveling: False`; no queued or in-flight jobs existed at deployment.

## Recurrence live — 2026-11-06 evening

Everything you decided is running: alerts (Gmail app password + received test), a
durable Production-mode Google grant (no 7-day expiry), automated encrypted off-host
backups to Cloudflare R2 with a passed restore drill, and the scheduler (12:00 and
20:00, public publication, 2.00/45.00 caps). The first scheduled video was published
publicly after you accepted its quiet-audio review finding:
https://www.youtube.com/watch?v=5KrRDyHQyU0. Videos scoring below the tolerant policy
or with unobservable audio stop and email you instead of publishing automatically.

Remaining watch items: R2 free tier (10 GB) versus ~20 MB/day media growth; recurring
uncertain holds again count against caps until reconciled; review the Google Cloud
console quotas for unattended upload volume. No action is required today.

## Historical — trial state of 2026-11-06 morning

The owner authorized one new private native-audio generation for at most 1.70 USD.
The provider catalogue and @techno-inno access passed preflight. One creative call
cost 0.000098 USD. One video request was submitted and its provider later returned
`failed` without final cost evidence. The 1.563840 USD generation reservation remains
held; the durable job is `owner_attention`, with one known generation ID. No quality
review, downloadable video, or upload exists. This one-trial authorization is spent.
A second identical failure (v2, 2.00 USD cap) and a successful Veo trial (v3) followed
the same day; see PROJECT_STATUS.md for the current state.

The earlier approval-quota handoff below is historical; it was resolved before this
trial ran.

The following “fresh consent needed” notes are historical and superseded by that
accepted new trial, while recurring operation remains unauthorized.

## Earlier preparation — native audio and recurring readiness

The turquoise-basin test is cancelled and must never be uploaded. Its former sound
acceptance question is withdrawn. No local audio improvement is requested.

The owner chose 15–20 seconds in one generation; the prepared default is 15 seconds,
native AI audio, no montage or added track. See docs/NATIVE_AUDIO_CONTRACT.md.
A future live sample requires fresh explicit consent because generation is currently
1.563840 USD plus preparation/review, exceeding the consumed former 1 USD cap.
No paid sample is running. Scheduling/global caps and spend/publication remain off.

Before recurring activation: validate one new native-audio cycle, configure and confirm
email alert delivery, choose an always-available offhost backup destination, and approve
recurring times/budgets/publication. Working Google consent need not be repeated.

## Historical handoffs — superseded where they request revival of the discarded test


- /admin now sends a browser without an active session to /login. The owner completed
  a fresh Google connection; live refresh and the exact @techno-inno channel passed.
  No further Google reconnect is needed unless evidence shows access changed.
- The extra review was explicitly approved and used once, but hit the same ten-second
  upload timeout. No upload. Actual 0.800174 USD plus 0.10 USD held remains under 1 USD.
- The upload timeout is corrected and installed after 148 passing regressions. The
  next distinct review was expressly approved and is running: at most 0.05 USD,
  maximum total exposure 0.950174 USD, original master/clips and uncertain holds preserved.
  Do not retry the two uncertain intents or repeat the newly authorized stage.
- Alerts still need private SMTP access and an authorized received test; automatic
  off-host destination and recurring times/budgets/publication remain undecided.

Earlier sections below are historical where they conflict with these verified updates.

## Current prelaunch handoff — 2026-11-05

- Owner selected admin.technoinno@gmail.com for alerts and this Mac for the first backup
  test. The encrypted copy and real isolated restore passed; no credentials need sharing.
- Owner reviewed and approved the three informational pages; they are now public:
  https://studio.technoinno.live/about, /privacy and /terms. Enter those URLs in Google
  Branding, save, then complete Audience production publication personally. A logo is
  optional. The agent's Branding page failed to load; the owner can open it.
- Owner personally reported Google publishing state En production after completing
  Branding/Audience. A fresh Connect YouTube is requested after the stopped trial;
  do not mark a durable grant confirmed from the old connection alone.
- Authenticated email sending is absent. A private local .runtime/email-alerts.env is
  prepared. Enter only a dedicated SMTP credential there, never a normal Google password
  or a secret in chat. An actual test message and ongoing delivery still need authorization.
- The separately authorized new sound trial generated both clips and the water-effects
  master, then stopped after a quality connection failure. No upload. Cost 0.800174 USD
  actual plus 0.05 USD held. The existing file is ready for owner preview. One additional
  review is prepared but awaits approval: at most 0.05 USD, maximum exposure 0.900174 USD,
  no new clips, no retry of the uncertain original intent. Earlier permissions are consumed.
- Always-available off-host destination and schedule remain to choose; the Mac test alone
  does not enable automated backups. Recurring times/budgets/publication remain unapproved.

## Earlier handoff — reusable workflow, 2026-11-05

The one-job private trial is complete: https://www.youtube.com/watch?v=G9wNpynDbPY.
Watch while signed into the owning Google account. It scored 91/100 with coherent
music; one minor finding passed the configured tolerant policy. Google confirms HD
processing and all six translations. Local matching copy: generated/private-trial/
blue-ceramic-leaf.mp4. No new video generation or publication is needed to inspect it.

The owner subsequently explicitly authorized two diagnostic/corrected-review calls
after the automatic-approval block. These have been used; do not infer permission for
more. Trial cost is 0.800908 USD plus 0.14 USD held for unresolved failed reviews,
under its 1.00 USD cap. Global recurring controls/caps stay off/zero. Review the sample
before planning unattended activation; do not repeat DNS/SSH or working Google consent.

Unattended launch also needs durable Google access (current console status unverified),
off-host backup/restore, outbound alerts to an authorized destination, two times and
explicit recurring caps/publication authority. Do not repeat working SSH/DNS/HTTPS or
Google consent unless a verified grant change requires it. See scheduled readiness.

## Earlier handoff — six-language public publication completed, 2026-11-05

The owner personally completed Google edit consent. The already-authorized update
then succeeded through the installed API: https://www.youtube.com/watch?v=qNsEQFHoMdk
is public, with English default and French, Spanish, Italian, Russian and Mandarin
(simplified Chinese) titles/descriptions. All six localized readbacks match; a public
unauthenticated metadata lookup also passed. Nothing further is required for this upload.

No new AI generation, translation purchase or media upload occurred. Scheduled
production and automatic spending/publication remain off. Future new production and
recurring operation remain separate decisions; do not repeat completed Google consent,
DNS, SSH or credential setup. The Testing-mode grant lifetime and off-host recovery
remain unattended-operation work, not blockers for this completed manual publication.

## Earlier private-upload handoff — superseded by the authorized next step

The first sonorized video was uploaded through the API as one private test:
[Watch while signed into the owner account](https://www.youtube.com/watch?v=qNsEQFHoMdk).
Google confirms processing succeeded in HD on @techno-inno. No new credential, consent,
DNS or SSH setup is needed. No additional AI generation was purchased. Scheduled
production and public publishing remain disabled, as requested. Viewing the result
and deciding whether to make this particular video public are the next owner steps.
Public visibility is a separate decision; do not infer authorization from this test.

The checklists below describe earlier handoffs and are superseded where they conflict.

## Current task list — YouTube only, 2026-11-04

Use admin.technoinno@gmail.com and the TechnoInno YouTube channel. Instagram and
TikTok are paused; their earlier account/app instructions below are deferred.
Do not create another email address or repeat OpenRouter/Google credential setup:
the keys/client credentials are already present in the local project `.env`.
Google consent, exact channel binding, token refresh and authorized channel reads are
verified live. OpenRouter presence is checked; paid generation has not been attempted.

Already supplied and checked: Web application client type; @techno-inno; root SSH
access to 203.161.61.3; Ubuntu 24.04; studio.technoinno.live A record resolves to the VPS.
No need to send these again. The public channel ID is UC8DbuevZRxVTWxltG9oDFRw.

Hosting setup is complete. Your installation authorization and personal certificate
agreement acceptance are recorded. Docker/Compose, Nginx and Certbot are installed;
API, PostgreSQL and Redis are healthy. All 25 checks passed both on the server and over
public HTTPS. The automatic certificate renewal/reload test passed.

Google connection is complete: the owner granted consent and the studio confirms
Connected: @techno-inno. A live Google token refresh and channel read passed. The former
Testing/test-user 403 is resolved. No need to repeat credential or consent setup.

The last known Google publishing status was Testing. Before unattended operation,
resolve its seven-day authorization/refresh-token limit through the appropriate
production/personal-use setup. [Google audience rules](https://support.google.com/cloud/answer/15549945).

Next owner decisions will concern a concrete paid sample/benchmark cap and a specific
private upload test, after implementation and a reviewable proposal. Neither is
currently authorized; daily production and public posts remain off.

The callback code is implemented and included in the deployed release. Private upload testing
and paid generation each need their own concrete authorization when ready.

Full current sequence: [YouTube launch handoff](docs/YOUTUBE_LAUNCH.md).

## Earlier planning checklist — superseded where it conflicts

No existing personal social account will be connected or modified. Keep ownership,
recovery settings, passwords, verification codes and legal acceptance with you.
Never send passwords, 2FA codes, recovery codes, API keys or refresh tokens in chat.

## Start here: dedicated brand email and handles

1. In a separate browser profile, open your chosen email provider's signup page
   (for example [Google signup](https://accounts.google.com/signup)). Create a dedicated
   brand identity, set your own password/2FA, complete verification and terms yourself.
   This isolates ownership and recovery from personal publishing accounts.
   Return only the new public brand email address, if comfortable sharing it.
2. Under that identity, create the [YouTube channel](https://www.youtube.com/create_channel),
   [TikTok account](https://www.tiktok.com/signup) and
   [Instagram account](https://www.instagram.com/accounts/emailsignup/). Complete any
   CAPTCHA, identity checks, age/region settings and terms personally. If an existing
   personal session appears, switch to the separate profile before continuing.
3. Try `thesatisfyinguniverse`, then `satisfyinguniverse`, then `satisfyinguniversehq`.
   These are candidate handles, **not confirmed available**. Check each platform's
   actual username field before claiming; search results or 404 pages cannot prove
   availability. Return claimed public handles/profile URLs only. On Instagram choose
   Professional → Creator or Business for API eligibility; no paid business service needed.

Draft social bios and banner direction are in docs/BRAND_STARTER.md. Final profile
image and banner are M2 assets, not yet created or uploaded.

## OpenRouter — after the account identity exists

Where: [OpenRouter](https://openrouter.ai/), [keys](https://openrouter.ai/settings/keys).
Create a project-specific account/workspace under the brand identity, personally accept
terms, and create a restricted key. Store it in the local `.env` or a secret manager;
never paste it here. A key alone does not authorize spending. Review COST_ESTIMATE.md
before explicitly authorizing a maximum benchmark amount. Do not buy credits or enable
auto top-up until you choose to do so. Return only “key configured” and the authorized
USD cap; do not disclose key contents.

## Google/YouTube application

Where: [Google Cloud Console](https://console.cloud.google.com/).
Using the dedicated brand Google identity, create a project, enable YouTube Data API v3,
configure OAuth consent and a Web application client. Initial scope: `youtube.upload`.
Later analytics scopes are separate. Verify actual quotas and consent-screen testing
restrictions in the console; choose a durable production OAuth configuration before
unattended launch. Do not assume test-mode refresh tokens are long lived.
After deployment origin is chosen, allow exactly
`https://YOUR-HOST/auth/youtube/callback` (planned route, not implemented yet).
Privately store client secrets; return project/client IDs and brand channel ID only.
Owner must complete OAuth consent; our implementation must display the selected channel.

## Instagram / Meta application — verification needed

Where: [Meta developers](https://developers.facebook.com/apps/).
Investigate Instagram API with Instagram Login, to avoid connecting personal Facebook
pages. Brand Instagram must be Professional. Proposed scopes to verify:
`instagram_business_basic`, `instagram_business_content_publish`; insights later.
Confirm app roles/testers, Standard vs Advanced Access, live-mode and business verification
requirements for this exact owner use case in the dashboard. Do not create a fake personal
identity. If Meta requires an administrator identity outside your permitted brand setup,
report that requirement before proceeding; no personal-account workaround is authorized.
Planned redirect: `https://YOUR-HOST/auth/instagram/callback`.
Prepare public privacy policy, data-deletion instructions and review screencast after
the real deployment exists. Return app ID, brand account ID and granted scope names only.

## TikTok — do not assume Direct Post approval

Read [intended use and required controls](https://developers.tiktok.com/docs/en/content-sharing-guidelines).
The proposed private unattended uploader is excluded by the documented intended-use
criteria. Creating developer credentials does not resolve this. No authorization or
upload flow is currently requested. Later choose manual export or investigate a genuinely
permitted approved integration. Paid third-party subscriptions require separate approval.

## Infrastructure and public launch

Docker is not installed/discoverable in this environment. If desired, install an
appropriate Docker/Compose runtime yourself, accepting applicable terms. Existing local
PostgreSQL tools allow development verification meanwhile. No hosting purchase is made.
Choose domain/server/storage only after reviewing actual quotes. Configure HTTPS, secret
storage, backups, OAuth redirects and notification destination before public deployment.
Return chosen deployment origin and “runtime ready,” not server passwords.

Public publishing and live paid runs are separate explicit owner authorization steps.
