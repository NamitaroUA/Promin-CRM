Copyright (c) 2026 Namitaro. All rights reserved. No permission is granted to copy, distribute, or modify this software.

# Promin (Promin CRM)

A web application for the IT club of the Boiarka Professional College of NULES of Ukraine. It improves communication between teachers and students about events held inside the college:

- **teachers** publish posts about events and about scientific, sports, civic and creative activities;
- **students** find events and report that they took part;
- **teachers** confirm the students' participation.

The interface is meant to be simple and clear for every generation. The site is optimised for phones first, with good desktop support. A leaderboard and an events calendar are planned.

> **This is an internal college system.** The project is not intended to be run or deployed by third parties. A single instance runs, managed by the author. Accounts are created by an administrator; there is no public sign-up.

## Features

### Public part
- Home page and "About" page.
- Log in, log out and password change (standard Django authentication). Signed-in users who open the login page go straight to the dashboard.
- A page in Ukrainian with a retry button instead of the raw "403 Forbidden" when a form's CSRF check fails.

### User dashboard (`/dashboard/`)
- **Home overview:** greeting, current semester, PR for the semester and all time, latest approved achievements, new posts; for reviewers also requests awaiting a decision and upcoming events.
- **Dashboard menu** on every page (Home, Feed, Achievements with a badge of pending requests, Help, Profile): a sidebar on desktop and a fixed bottom bar on phones.
- **Design** in the club colours (blue and yellow), built from mock-ups approved by the author.
- **Profiles:** avatar (compressed in the browser), an "about" text and activity directions (approved participations per post type). The avatar and text are editable by the owner. The phone number is visible only to the owner and teachers; other users see only approved achievements.
- **Post feed.** Users in the **Editor** group create and edit posts. Only the author of a post can edit it. A post can have event start and end dates, a cover image and up to 10 gallery images, compressed in the browser to ≤ 100 KB.
- **Uploads:** a chosen photo or file can be removed before the form is saved.
- **Deleting posts:** the author (Editor) deletes their own post, a Root Editor any post, after a confirmation page. The post disappears from the feed and its cover and photos leave storage, but its requests, decision history, certificates and PR stay; links to it are shown as inactive with a "пост видалено" mark.
- **Discord announcements:** when a post is published through the site form, a message with its title, link, type, dates, author and cover is sent to a Discord channel. The webhook is set in the `DISCORD_NEW_POST_WEBHOOK` environment variable; without it nothing is sent. Mentions are disabled, and a failed announcement never affects the post.
- **Help page:** FAQ edited in the admin, tabs per role, search, an explanation of PR and a contact email.

### Reputation (PR)
- The reviewer chooses the PR when approving a request: 0, 5, 10, 15 or 20, with an optional comment.
- The decision can be changed later, and an approved request can be rejected later (a reason is required).
- Every decision is stored in a full decision history shown on the request page.
- PR is counted per semester and for all time. The academic year has two semesters: 1 August – 31 December and 1 January – 31 July; PR counts in the semester of approval.

### Achievements pages
- Students see their own requests with status tabs, filters and a PR summary.
- Reviewers see requests with status tabs and filters (by student, post and so on) and a list of students.
- Each request has its own page with the certificate, post, decision form and history.

### Event participation requests
- **Submitting a request.**
  - Any user except the post's author can submit one request under a post: a description of their role (e.g. "first place, team captain") and, optionally, a certificate.
  - While the request is pending, it can be edited or withdrawn.
  - A rejected request can be corrected and resubmitted.
- **Review.**
  - The post's author sees the requests on the post page and on the achievements page. They can approve a request (choosing the PR) or reject it, optionally giving a reason.
  - The **Root Editor** role (a Django group) can review requests under any post.
  - Nobody can review their own request.
- **Certificates.** JPG, PNG and PDF. They are compressed **in the browser** to ≤ 100 KB, because Supabase storage is limited and the server on Vercel must not do heavy processing.
  - Images are downscaled and re-encoded to WebP, or to JPEG if the browser cannot encode WebP.
  - The first three pages of a PDF are stitched into a single image.
  - The server only performs cheap checks of the size and the real file type.
  - A file is removed from storage together with its request, or when it is replaced by a new one.
- **Admin.** Django admin shows requests together with their certificates. It has bulk "Approve" and "Reject" actions, and files uploaded through the admin go through the same validation as on the site.

## Stack

| Part | Technologies |
|---|---|
| Backend | Python 3.14, Django 6.0 |
| Database | PostgreSQL (Supabase) via `dj-database-url` and `psycopg` 3; SQLite locally when `DATABASE_URL` is not set |
| Files | Supabase Storage (S3-compatible) via `django-storages` and `boto3`; file links are temporary and signed. Locally, with `DEBUG=True` and no Supabase settings, files are kept in `media/` |
| File processing | Pillow (server-side validation); in the browser, the Canvas API and [pdf.js](https://mozilla.github.io/pdf.js/) 4.10.38 (legacy build, Apache-2.0, vendored in `users/static/vendor/pdfjs/`) |
| Frontend | Django templates, CSS, plain JavaScript with no framework or build step |
| Hosting | Vercel |

## Structure

```
promin/      project settings, root URLs
frontpage/   public pages (home, "About")
users/       users, dashboard, posts, participation requests
monitoring/  error log: warnings and errors stored in the database
  models.py        User, Post, PostAttendance, Attachment
  views.py         dashboard, posts, requests, review page
  forms.py         PostForm, AttendanceForm
  validators.py    server-side certificate validation
  signals.py       removal of files from storage
  static/js/certificate_compress.js   in-browser file compression
templates/   login and password change pages
```

## Administration

- Users are created by an administrator in the admin (`/admin/`).
- The **Editor** (publishing posts) and **Root Editor** (reviewing any request) roles are assigned in the user's "Groups" field. Both groups are created automatically by the migrations.

### Storage cleanup
- File sizes are stored in the database, so storage usage is known without asking Supabase. Superusers see it in the admin ("Сховище").
- When usage reaches 80 % of the 500 MB limit, photos of the oldest posts are removed until it drops to 70 %: gallery images first, then covers. Posts whose event ended less than a year ago are not touched. Certificates and avatars are never removed.
- The cleanup runs daily through Vercel Cron (`vercel.json`, protected by the `CRON_SECRET` environment variable) and can be started manually from the admin page. Each run is recorded in the error log.

### Error log
- Warnings, server errors and CSRF failures are stored in the database for 30 days (Vercel's free plan keeps runtime logs for one hour). Each entry has the time, source, message, traceback, address, user and browser; request bodies, cookies and IP addresses are not stored.
- Superusers read it in the admin under "Моніторинг → Журнал помилок" (read-only).

## Tests

For the developer:

```bash
python manage.py test users monitoring
```

The tests use a temporary database and in-memory storage, so nothing is uploaded to Supabase.

## Use of AI in development

The author wrote the base of the project by hand: the structure, the public pages, authentication, the user and post models, post editing and the Supabase and Vercel setup (all commits up to and including `a29e0bf`).

Later features were developed with the help of Claude Code (Anthropic Claude models): participation requests, reputation and achievements, profiles, the help page, in-browser file compression, the dashboard design and the automated tests. The author set the requirements, approved each step before it was implemented, **reviewed and tested the code** and approved every merge. Commits written with AI carry a `Co-Authored-By: Claude …` line.
