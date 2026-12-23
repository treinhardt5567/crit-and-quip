# Privacy Policy — Crit & Quip Daily Clips

**Effective date:** December 23, 2026
**Last updated:** December 23, 2026
**Contact:** treinhardt5567@gmail.com (channel owner/operator)

> Note: replace the contact address above with the email you want Google to see
> (it must match or be reachable from the Google Cloud project's support email).

## 1. About this application

Crit & Quip Daily Clips ("the application", "we", "us") is a **private, single-user
tool** operated by the owner of the YouTube channel **@critandquip**
(https://www.youtube.com/@critandquip). It automates clipping, reviewing, and
publishing of short-form video content that the owner creates or is licensed to
publish.

The application is **not offered to the general public**, has **no end users other
than its operator**, collects no analytics, runs no advertising, and sells no data.

## 2. Google user data we access

When the operator authorizes the application with a Google account, the application
requests and uses only the following Google API data, solely to perform uploads and
metadata management on the operator's own channel:

- **YouTube account information** (identity of the signed-in account) — used only to
  confirm the application is acting on the operator's own channel.
- **Video uploads** (`youtube.upload` scope) — the application uploads short-form
  videos (Shorts/Reels) created by the operator to the operator's own YouTube channel,
  and sets title, description, visibility, and similar metadata on those uploads.
- **Channel and playlist management** (limited `youtube` scope) — the application may
  read channel/playlist information for the operator's own channel to schedule and
  track publishing.

We do **not** request access to Gmail, Drive, Google Photos, Google Calendar, or any
other Google service data.

## 3. How we use that data

- To upload videos and set their metadata on the operator's own YouTube channel.
- To track upload status, retries, and publishing schedules for the operator's channel.
- To display channel health information (e.g., upload quotas, video privacy state) to
  the operator on a locally served dashboard.

We do **not** use Google user data for advertising, profiling, machine-learning
training, or any purpose unrelated to operating the operator's channel. We do not
sell, rent, or share Google user data with any third party.

## 4. Where data is stored

- **OAuth credentials and tokens** are stored only on the operator's own computer,
  inside the application's private `appdata` folder (for example `yt_token.json`),
  and in GitHub Actions repository secrets when the optional cloud upload runner is
  used. They are never transmitted to any server we operate.
- **Clip metadata, schedules, and upload state** are stored as plain JSON files on the
  operator's own computer.
- **Uploaded videos** are stored by YouTube/Google under the operator's own channel,
  subject to [Google's Privacy Policy](https://policies.google.com/privacy) and the
  [YouTube Terms of Service](https://www.youtube.com/t/terms).

## 5. Data retention and deletion

- The operator may delete any stored token, metadata file, or uploaded video at any
  time. Revoking the application's access at
  [security.google.com/settings/security/permissions](https://security.google.com/settings/security/permissions)
  immediately cuts off all further data access.
- No data is retained after access is revoked other than what the operator chooses to
  keep locally or what YouTube retains per its own policies.

## 6. Children's data

The application is not directed to children and does not knowingly collect any
information from anyone other than its operator.

## 7. Changes to this policy

If this policy changes, the updated version will be published at this same URL with a
revised "Last updated" date.

## 8. Limited Use disclosure compliance

Our use and transfer of information received from Google APIs to any other app will
adhere to the [Google API Services User Data Policy](https://developers.google.com/api-client-library/python/guide/aaa_terms),
including the Limited Use requirements. In short: we do not transfer Google user data
to third parties, do not use it for advertising, and do not allow humans to read it
except (a) with the operator's permission to security, fraud, or legal reasons, (b)
to comply with law, or (c) in aggregated, non-personal form.

---

*This policy covers only the Crit & Quip Daily Clips application. Data processed
directly on YouTube itself remains governed by Google's own policies.*