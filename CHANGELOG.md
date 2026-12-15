# Changelog

## 1.3.0 — 2026-12-14

- **Read-alongs can start in the evening, while the computers are free.** Storyteller alignments no longer have to wait for the overnight window. Set "Start early from" (for example 18:00) and the address of a "are the computers free?" check in Settings → Book requests and read-alongs; from then until the start time Omnarr starts a book only when that address answers within 5 seconds that nobody is using them. If the check can't be reached, says no, or gives an unreadable answer, Omnarr just waits for the next check, without an alert. From the start time to the stop time nothing changes. The nightly limit and the one-book-at-a-time rule count the evening and the following morning as one night. Off by default (leave "Start early from" empty).

## 1.2.1 — 2026-12-14

- **Keep-looking sees subtitled titles as arrived.** A book wanted as "A Parade of Horribles" was never counted as arrived when the library title was "A Parade of Horribles - Dungeon Crawler Carl, Book 8", so it would have been fetched again after two days. The library title's head before a " - " or ": " separator is now compared too, when what follows names a series or volume. The author and volume checks are unchanged, so another volume or another author still doesn't count.
- **More foreign editions are skipped.** Listings with no language word were getting through, such as an Italian edition of Nemesis Games ending "L'esodo". Omnarr now also skips an elided article before a lowercase word (l'esodo, d'oro, dell'arte) and words such as edizione, edición, Ausgabe, uitgave, traduzione and Übersetzung. English titles with apostrophes (Ender's, O'Brien, D'Artagnan, L'Engle) are unaffected.

## 1.2.0 — 2026-12-14

- **The other half of a book.** When a book shows up in only one format, Omnarr can keep looking for the other one (ebook for an audiobook, or the reverse). Settings → Book requests and read-alongs. Off by default. A daily limit and a cap on open searches keep it from flooding your download client, and it can slowly work through books you already had in one format. It skips study guides, foreign editions, box sets and bundles, samples, lectures, audio-only productions, reference books, and books you already own under another entry (including a shorter title or a series-prefixed one). It pauses when an index rebuild looks broken. A search that finds nothing three times, or nothing in 14 days, is parked; "Search again" retries it.
- **Storyteller read-alongs start themselves.** Storyteller imports a new audiobook + ebook pair but waits for someone to press "process". Omnarr can start one at a time inside a time window you pick (for example overnight), with a nightly limit. Off by default. Failures and books Storyteller can't align are reported once rather than retried endlessly.
- **Keep-looking no longer re-downloads books it already got.** It used to compare only the first author's last word, so a book filed under a garbled author name (common in Calibre) never counted as arrived, and a new copy was fetched every two days. Matching now handles reordered and garbled credits, accents (Brontë, Nesbø, Miłosz), and numbered volumes, and never counts a study guide as the book. A download labelled with a different volume number than the one you asked for is now skipped. If a finished download still doesn't match, Omnarr fetches one more copy at most, then marks the request "Needs attention" and tells you.

## 1.1.0 — 2026-12-04

- **Music.** Omnarr now shows the music libraries from Jellyfin. Tagged albums play as one item, with their tracks as chapters. Untagged recordings, such as DJ sets, each appear as their own "mix". Everything plays in the built-in audio player, and each person resumes from their own place.
- Music is a per-account switch ("Music" under account permissions). It's off by default and always on for admins. Without it, music doesn't appear in search, home rows or work pages.
- Files a browser can't play directly (AIFF, ALAC) are converted on the fly.
- Recordings tagged with a placeholder album (rekordbox writes "Unknown Album") are each their own mix, credited to the artist they name, rather than being lumped together as one album.

## 1.0.21 — 2026-12-04

- Early build of the music feature, released before 1.1.0. Use 1.1.0.

## 1.0.20 — 2026-12-04

- **Fixed: wanted books grabbing the wrong torrents.** A wanted book with a short or common title ("1984", "Cosmos", "Brave New World") matched any listing with those words in it, so Omnarr kept trying textbooks, albums and comics, and the failed ones filled up your download client. A listing now has to name the author or be just the title. Translations, audiobooks and films are skipped when you asked for an ebook, and so are torrents with no seeders.
- After three failed downloads in a row, a wanted book waits three days before trying again instead of moving straight on to the next listing.

## 1.0.19 — 2026-12-01

- **Fixed: spaces vanishing in the search bar.** If you paused for a moment right after typing a space, the search box could delete it. Omnarr no longer rewrites the box while you're typing.

## 1.0.18 — 2026-10-16

- **Better "For you" on real libraries.** A series or film franchise now counts as one taste, and only the themes most of its books share count: sixteen Wheel of Time novels no longer outvote everything else, and reasons name the series ("about dystopia, like The Hunger Games and Red Rising"). Reasons never lead with a broad shelf like "fantasy".
- Movie & TV picks start from one title per franchise, more of them, in a different mix each day, and credit at most two picks to one title.
- Box sets, trilogies, "(series) 1-4", screenplays, companion books and other countries' titles of books you own (Philosopher's Stone / Sorcerer's Stone) are left out; "Stories about…" skips books from before 1900. More bookkeeping labels from Open Library and TMDB are ignored.
- Taste notes match short words too ("end of the world" no longer matches anything about the world).

## 1.0.17 — 2026-10-16

- **One search for everything you can request.** "Not in your library?" now has a single button that searches books and movies & TV together and shows both. Before, there were two buttons and it was easy to search only movies.
- **Search books by author.** Book search used to match titles only, so searching "Stephen King" found books *about* him. When a search is an author, Omnarr now lists their best-known books first (the ones you don't have yet first), and it forgives misspellings of authors in your library: "Steven King" shows Stephen King.
- Single books are listed before box sets and collections, unless you're searching for a set.

## 1.0.16 — 2026-10-14

- **"For you" learns what your library is about.** Omnarr now looks up each book's subjects on Open Library and each movie and show's keywords on TMDB (through Seerr), once per title, and builds a profile from the themes that are unusually common in what you've read and watched ("first contact", "dystopia", "end of the world"), not just broad genres. Suggestions explain themselves with it: "Because of Arrival, and it's about first contact, like Children of Time and The Expanse".
- **New: More from authors you collect.** Well-known books by the authors you read most that you don't have yet, ranked by your themes, ready to request.
- **New: Stories about what you love.** Books on your strongest themes, by anyone. Newer and well-known books are preferred over much-reprinted old ones; other languages, box sets, study guides and unreleased books are left out.
- **Movie and show picks** are re-ranked by your themes.
- **Your taste (Settings → My account).** "My library is what I've read and watched" for people who read or watch on other apps: everything you own then counts as liked. "More of" and "Less of" notes in your own words lift or drop matching suggestions. The section also shows the themes Omnarr has found so far.
- Open Library is asked gently (one request a second, a batch per refresh, so a large library fills in over a few refreshes), and when it's down Omnarr stops asking for 15 minutes instead of waiting on every request.

## 1.0.15 — 2026-10-14

- **"Ready to watch" for movie and TV requests.** Omnarr now remembers who asked for each movie or show and tells that person (email, or your notification webhook) once it can actually be played in Jellyfin or Plex, not just when a file lands. Shows say when only the first episodes are in. The message links straight to the title (set your public address in Settings for the link). Members see their movie and TV requests in Activity → Requests, with a Watch button once they're ready. Requests that never turn up are dropped after 180 days.
- **Stalled Private downloads get replaced.** A Private download that gets nothing new for 6 hours (including ones that never start) is removed with its partial files. If it was for a known scene, the scene goes back on the list and a different copy is picked: the dead one, and the same release posted on another site, are skipped. After three dead copies the scene is set aside. At most three are replaced per check, and finished downloads are never touched, so seeding for your ratio carries on. (Sonarr and Radarr downloads are left to those apps or decluttarr.)

## 1.0.14 — 2026-10-13

- **Private downloads get renamed reliably.** Finding a finished download in Stash searched for any word of its file name, so the right scene was often outside the first page of results and the file was skipped. It now searches for the exact name.
- Matching a download to its request also compares against just the studio and title (long tag lists in release names used to drown the match), and a request whose own download is still running waits instead of taking a finished neighbour's file.

## 1.0.13 — 2026-10-13

- **qBittorrent 5 logins.** qBittorrent 5.x answers a correct login with an empty reply instead of "Ok.", so Omnarr's Test called a right password wrong and the Private download renamer couldn't sign in. Both now accept the old and new replies.

## 1.0.12 — 2026-10-11

- **Big visual movies in 4K.** Name a Radarr quality profile in the Radarr connection ("4K quality profile for big visual movies") and newly added sci-fi, fantasy, animated and adventure blockbusters from 2008 on move to it and get searched in 4K. Everything else keeps its profile. Only movies added after you turn it on are touched, each once, so moving one back by hand sticks.

## 1.0.11 — 2026-10-11

- The 1.0.10 changes, released properly (1.0.10's build stopped on an out-of-date test and was never published).

## 1.0.10 — 2026-10-11

- **Downloads explain themselves.** Each Sonarr/Radarr download in Activity says in plain words what's going on (downloading from N people, waiting in line 40 of 246, stuck because nobody is sharing it, downloaded but couldn't be added to the library and why, already in your library) and when it should arrive. Connect qBittorrent for the details from qBittorrent itself.
- **Coming up:** the next two weeks of episodes and movies you're waiting on.
- **Health (admins):** problems Sonarr, Radarr and Prowlarr report about themselves, such as failing indexers, with a link to how to fix each.

## 1.0.9 — 2026-10-11

- **Get scenes from Find.** Every scene Find suggests has a Get button: tap it on as many as you like. Each one is looked for in the background and downloads by itself when a clear match turns up (the right studio plus performers, or the scene code), never a guess. They share the Following tab's list, now called Wanted scenes, with a Remove button while one is still being looked for. Older scenes are looked for at least two weeks.

## 1.0.8 — 2026-10-10

- **Play Stash scenes in Omnarr.** Unlocked Private scenes have a Play button in Omnarr's own player: the file itself when the browser can play it, otherwise Stash's on-the-fly conversion, both through Omnarr. Your place is saved in Omnarr, and for the owner in Stash too (a finished play counts as a play there).
- **Read adult comics in Omnarr.** Private comics show Read again. Nothing from Private is ever saved for offline reading.

## 1.0.7 — 2026-10-10

- **Private downloads tidy themselves.** Connect qBittorrent (Settings → Connections, under Private) and each finished download gets its real details in Stash (title, date, studio, performers, tags) and a proper file name, "Studio - 2025-06-09 - Title (Performers).mp4". qBittorrent does the renaming, so it keeps seeding. Details come from StashDB when it recognises the video, else the StashDB scene it was downloaded for, else a StashDB match on studio and title, else the release name.
- New downloads show up in Omnarr within a few minutes instead of at the next 15-minute refresh.

## 1.0.6 — 2026-10-10

- **Gay only** switch in Find (remembered, and used by Follow too). Sites with gay sections (PornoLab has ten) are searched only in those; other sites keep only adult releases that say gay or come from the studio or scene you asked for. StashDB suggestions are limited to all-male scenes.
- **Search by scene type.** Type or tap types like solo, group, gangbang, DP, bareback, twink, daddy or animated. Omnarr searches with the words uploaders tag them with (DP = double penetration; animated = animation, cartoon, 3D, yaoi) and only counts a release as a match when its tags include every type you asked for.

## 1.0.5 — 2026-10-10

- **Private search offers new scenes.** Searching in Private now shows "Find new scenes for …" right under the heading, which opens Find with your words already searched. The banner button is easier to spot too.
- **Studios however you spell them.** "Fratx", "fraternity x" and "FraternityX" all mean the same studio: Omnarr checks StashDB's names and nicknames, ignores spaces, and searches the spelling uploaders use (FratX scenes are mostly posted as FraternityX). Follows match a studio's nicknames too.
- A short numeric scene code (like "485") only counts as a match together with the studio.

## 1.0.4 — 2026-10-10

- **Find new scenes (Private, admins).** "Find & follow" in the unlocked private section searches your adult indexers the way uploaders actually name things. Omnarr first looks your words up on StashDB (through Stash's saved key) to work out the studio, performers and scene, then searches several spellings at once (the studio as one word or a domain, performers' first names, the studio's scene code, scene-style dates) and ranks results by how well they match what you meant, saying why. Pick one of the scenes it suggests to narrow it down. Download sends the release through Prowlarr to its download client.
- **Follow studios and performers.** New scenes from what you follow download by themselves when there's a clear match (the studio plus its performers, or the scene code). Omnarr checks every 6 hours, skips scenes already in Stash, and keeps looking for 45 days.
- **Stash picks up downloads.** Set a downloads folder on the Stash connection and Omnarr has Stash scan it and identify new files on StashDB.

## 1.0.3 — 2026-10-10

- Making your own BookBridge login works: Omnarr now reads the form token BookBridge 7.8 puts on its admin pages.

## 1.0.2 — 2026-10-10

- **Make your own app logins.** Under Use on your devices, people can create their own login in Jellyfin, Audiobookshelf, Komga, Calibre-Web, Storyteller, RomM and BookBridge with their Omnarr username and a password they pick (Omnarr doesn't keep it). The logins are linked to their Omnarr account straight away, so their progress lands in their own accounts. Calibre-Web also gives them a personal Kobo sync address, with step-by-step instructions for the Kobo, and BookBridge is set up with their own Audiobookshelf, Calibre-Web and Storyteller logins so their Kobo, audiobook and read-along places stay in step. Adult libraries stay hidden unless they're allowed. Switch it off in Settings → Help for your devices. Calibre-Web, Storyteller and BookBridge need an admin login in their connections; RomM needs a token with users.write. Deleting someone's account also removes the logins made for them.
- **Who's playing.** Admins see, at the top of Activity, what people are watching, listening to and reading in Omnarr right now (with the episode), and each person's recent history.

## 1.0.1 — 2026-10-10

- **Ask for private access.** Connect Tailscale (Settings → Connections) and people can ask for private-network access from Use on your devices. You approve it in Activity → Requests; Omnarr then creates a single-use invite that shares just this machine with their own Tailscale account, and shows it to them with setup steps. Removing someone cancels an unused invite, and tells you who to remove in Tailscale if they had already accepted.
- **Comics go to your comics library.** Set a comics folder under Uploads and sharing, and uploaded comic archives go there, as do comic EPUBs (the fixed-layout, picture-per-page kind stores sell), repacked as CBZ with the same pages. Komga rescans right away.

## 1.0.0 — 2026-10-10

Omnarr 1.0. Everything from the 0.x releases, plus:

- **Use on your devices.** A built-in help page for everyone you invite: installing Omnarr on a phone, sending books to a Kindle, Kobo or other e-reader, listening, and watching on a TV. Steps that need a permission only show to people who have it. Admins can add their own notes and the addresses of Jellyfin, Audiobookshelf, Komga and an OPDS catalog (Settings → Help for your devices); each of those sections appears only once it's filled in, and marks apps that need a private network such as Tailscale.
- **Request books and comics from search.** When a title isn't in the library, search now offers books and comics to request, not just movies, TV and games.
- **Plex.** Movies and shows from Plex: library, artwork, episodes, in-browser playback, watched progress and downloads. Plex web-app addresses (…/web) are accepted.
- **ReadMeABook** can take audiobook requests instead of Shelfmark.
- **Bring your own apps:** a custom library feed (JSON), a custom request webhook, and Python plug-ins. See docs/extending.md.

## 0.5.6 — 2026-10-04

- Audiobooks keep trying to reconnect when the connection drops and comes back: several retries, a little further apart each time, instead of stopping after the first failed attempt.
- If the stream can't come back, the player pauses and says so, and pressing Play starts it fresh.
- No more misleading "Press Play to start playback" while it's reconnecting.

## 0.5.5 — 2026-10-04

Audiobook playback on phones:

- **Resuming after a pause reconnects.** Phones drop the stream while it's paused (earbud out, lock screen), and resuming on the dead connection looked like playing with no sound. Omnarr now reloads the stream at the same spot when you resume after a pause, retries quietly after a dropped connection, and a watchdog reconnects if playback says it's playing but isn't moving.
- **Earbuds back in / lock-screen Play always resume**, including from that stuck state.
- **No more blank screen when reopening the home-screen app** on a slow connection: the app waits at most 3 seconds for the server, then opens from its saved copy.
- The offline helper no longer sits between the player and audio/video streams (Safari mishandles that); it only handles the app itself and books saved for offline.

## 0.5.4 — 2026-10-04

- Fixed: videos that need transcoding didn't play in current Chrome. Chrome now claims it can play HLS streams itself but fails on them; Omnarr uses its built-in HLS player wherever it works and falls back to the browser's own only when needed (older iPhones).

## 0.5.3 — 2026-10-04

- Related lists and suggestions also skip works Wikidata marks as an edition of another work or as published in another language (e.g. a Norwegian edition of *A Game of Thrones*).

## 0.5.2 — 2026-10-04

- Related lists and suggestions skip translations and other editions of the same book.
- A film or series of a book you read says so ("The screen version of …").

## 0.5.1 — 2026-10-04

- Suggestions are more varied:
  - at most three picks are credited to any one title;
  - unreleased books and other-language editions are left out;
  - related movies and shows appear only when they can be requested.

## 0.5.0 — 2026-10-04

- **Read-alongs in Omnarr.** Storyteller books play with the narration and highlight the
  sentence being read, turning pages as it goes:
  - tap a sentence to play from it;
  - speed control, and lock-screen controls on phones;
  - the ~1 GB read-along file is never downloaded whole: Omnarr opens it like a folder and
    streams one chapter and one audio clip at a time, with seeking.
- **For you.** Suggestions on the home page, each with the reason it was picked:
  - the next book in series you're reading (owned or not);
  - unread books in your library by authors, worlds and genres you like;
  - movies and shows like the ones you have (TMDB, through Seerr);
  - adaptations and companions of what you loved.

  It learns only from each person's own history in Omnarr, plus the owner's Calibre star
  ratings. Nothing new leaves your server, and adult items are never suggested.
- **Save for offline** (installed app): comics and ebooks can be kept on the device for reading
  without a connection. Your place is saved and sent when you're back online. This is for
  people allowed to save files to their device. Read-alongs aren't available offline yet.
- **Your own BookBridge login.** Anyone with an e-reader on BookBridge can link their own KOSync
  login in My account, so the ebook and read-along readers keep their place in sync too.
- Komga issues whose title is a file name show as "Series #N".

## 0.4.0 — 2026-10-04

**Read in Omnarr.** Comics and ebooks now open in Omnarr itself, like video and audiobooks.

- **Comic reader** for everything in Komga (CBZ, CBR, PDF and image EPUBs):
  - page by page, fit to screen or fit to width;
  - two-page spreads on wide screens;
  - right-to-left for manga;
  - swipe, tap or arrow keys;
  - "Next" at the end of an issue.

  Pages stream one at a time through Omnarr, so Komga's key never reaches the browser.
- **Ebook reader** for Calibre EPUBs: a table of contents, font size, light, sepia and dark
  themes, and paged or scrolling layout.
- **BookBridge position sync.** Add BookBridge's address and your KOSync login to the BookBridge
  connection, and the ebook reader becomes one of your synced devices (admins). It opens where
  your e-reader, Storyteller or Audiobookshelf left off, and where you stop is passed back to all
  of them.
- **Everyone's place is saved**, and it feeds Continue like everything else. It's kept in Omnarr
  under each person's account, so nobody needs a Komga login. For admins, comic pages are also
  saved to Komga, so Komga's own reader and apps stay in sync.
- Reading is allowed for everyone who can browse. Note that the ebook reader loads the whole
  EPUB into the browser. Comics load page by page.
- Comic issues whose Komga title is just a number ("Part 01") show as "Series #1".
- Fixed: audiobooks sorted below everything else in Continue (Audiobookshelf's timestamps are
  now stored the same way as the other apps').

## 0.3.4 — 2026-10-04

- **Comics you're reading in Komga show up in Continue.** Omnarr now reads Komga's reading
  position (for the account whose API key Omnarr uses), so comics count as in progress or
  finished like books, audiobooks and shows.

## 0.3.3 — 2026-10-04

- **Adult comics and books go in the private section.** Komga books whose series is rated
  18+ (ComicInfo "Adults Only 18+") and Calibre books tagged NSFW, XXX or 18+ now only show
  in the PIN-locked private section. The Calibre tags can be changed (or turned off) in the
  Calibre connection.
- Notifications can never interrupt the request or upload that triggered them.

## 0.3.2 — 2026-10-04

- **Request approvals.** A new *can ask* permission sits between guest and family. Those
  people's requests (movies, shows, books, comics, games) wait in **Activity → Requests**
  until an admin approves or declines them, and they can withdraw their own. Invitations have
  a *Friend (asks first)* preset.
- **Notifications (optional).**
  - A webhook connection sends events to ntfy, a Discord channel, a Home Assistant webhook,
    or anything that takes JSON. You can limit which events it sends.
  - People can add an email address and get "your request is ready / was approved / was
    declined" emails, which needs the Email connection.
  - Admins are emailed when something needs approval.
  - Events: request ready, approval needed, request decided, someone joined, upload received.
- **Add to Home Screen.** Omnarr has an app icon and opens full screen when saved to a phone's
  home screen (iPhone and Android).
- Requested comics: Komga is asked to rescan again 10 minutes after the download, in case
  the file arrived late.
- Security headers are on every response, including sign-in errors.

## 0.3.1 — 2026-10-04

- **One Omnarr account is enough.** Playback position, finished items and "Continue" are now
  saved by Omnarr itself for everyone. Nobody needs their own Jellyfin or Audiobookshelf
  account. Linking one (Settings → My account) is optional and also keeps it in sync there.
  Watched episodes and movies on a show's page come from the same record.
- **Ready for a public address** (e.g. Tailscale Funnel or a reverse proxy):
  - secure cookies over HTTPS;
  - security headers, and "don't index" for search engines;
  - a *Public address* setting that invitation links always use;
  - docs for `FORWARDED_ALLOW_IPS`, so the sign-in lockout counts each visitor separately.

## 0.3.0 — 2026-10-03

**Accounts, sharing and files.** One release covering what was planned as 0.3 and 0.4.

- **Multiple accounts.** Each person signs in with their own username and password.
  Upgrading is seamless: your existing password becomes the `admin` account, and every
  signed-in browser stays signed in.
- **Roles and permissions.** Admins manage connections, users and the library. Members get
  switches: *can request downloads*, *can save files to their device*, *can upload*, and
  *private section*. A guest (everything off) can browse and play but can't make the server
  download anything.
- **Invitations.** Create a single-use sign-up link that carries the permissions it grants.
  Copy it and text it, or have Omnarr email it (new optional *Email* connection: any SMTP
  server, Gmail with an app password).
- **Per-person progress.** "Continue", In progress and Finished are each person's own, read
  from their own Jellyfin user and Audiobookshelf API key (Settings → My account). Members
  who haven't linked theirs see no progress, never the owner's.
- **Playback writes to your own accounts.** Without a linked account, playback still works
  but nothing is saved, and the player says so.
- **Private section per person.** Each person has their own PIN, and admins choose who can use it.
- **Save to device.** Download the original file of anything you can see: an ebook (any
  Calibre format), a read-along EPUB, an audiobook, a comic, a movie or a game.
- **Uploads.** People with permission can upload ebooks, comics and audiobooks to drop-off
  folders an admin chooses (e.g. the Calibre-Web-Automated ingest and an Audiobookshelf
  library). There are type and size limits, and every upload is logged.
- **Home Assistant:** each HA user gets their own Omnarr account automatically. The first one
  becomes admin.
- The Activity log records who did what: requests, downloads, uploads and account changes.

## 0.2.5 — 2026-10-03

- **Requested comics go to Komga.** The comic format now only accepts comic archives
  (cbz/cbr/cb7), which a small server setup routes to Komga (see "Requested comics → Komga"
  in the README). When Shelfmark finishes a comic, Omnarr asks Komga to rescan, so it
  shows up now rather than at Komga's next scheduled scan.

## 0.2.4 — 2026-10-03

- **Request related books and comics.** Books and comics in a work's related list now have a
  Request button, like movies and shows. Books ask ebook or audiobook; comics request in one
  click. Omnarr then keeps looking (Shelfmark) until a good copy arrives, retries failed
  downloads with the next-best copy, and searches again every few days. "Choose a copy myself"
  is there for picking by hand.
- New **comic** format for the keep-looking list. It's searched as an ebook and accepts
  cbz/cbr/cb7/epub/pdf, and it counts as arrived once it shows up in Komga or Calibre.
- Fixed: cancelling the copy picker could throw an error.

## 0.2.3 — 2026-10-03

- Related shows and movies with a TMDB id match your library only by that id. The 2010
  "The Last Airbender" film no longer shows as owned because you have the animated series.
- Book lookups also try the subtitle, so "Avatar, the Last Airbender: The Reckoning of Roku"
  is found as "The Reckoning of Roku".

## 0.2.2 — 2026-10-03

- **Related works for everything, not just books.** A show, movie, book or comic page now lists
  the rest of its world: the same media franchise or series, works based on it, and what it was
  based on. Results are grouped under "On screen & in games" and "Books & comics". Shows and
  movies are looked up by their exact TMDB/TVDB/IMDb ids. For Avatar: The Last Airbender, that
  finds The Legend of Korra, the 2010 film, the 2024 live-action series, the 2026 film, the
  games, the Kyoshi and Yangchen novels and the Dark Horse comics.
- Items you already own open directly. Shows and movies can be requested (Seerr), and so can
  games (ROMarr).
- Fixed: book lookups missed authors whose Wikidata name is stored as a language-neutral
  ("mul") label, such as J. K. Rowling, so their books found no adaptations.
- Filters out franchise noise: characters, seasons, soundtracks, parodies and series/collection entries.

## 0.2.1 — 2026-10-03

- **Starter lists.** About 70 well-known book→screen adaptations (Silo, Dune, Harry Potter,
  The Hunger Games, The Expanse, Game of Thrones…) and 8 shared universes (Middle-earth, the
  Cosmere, Asimov's Foundation universe, Dune, the Enderverse, Realm of the Elderlings, Riftwar,
  Hainish) work out of the box. Your own `config.yml` lists are added on top, and
  `starter_lists: false` turns the built-in ones off.
- Universes order their series as listed, then by number, so a world's series no longer interleave.
- Housekeeping: modern FastAPI startup (lifespan), and current GitHub Actions versions.
- The Home Assistant add-on has been tested on a real Home Assistant OS install.

## 0.2.0 — 2026-10-03

- **Home Assistant add-on** ([omnarr-ha](https://github.com/tamengual/omnarr-ha)). Omnarr opens
  from the sidebar, and you're signed in through Home Assistant. That sign-in is trusted only
  for requests from HA's ingress proxy, and only when running as the add-on.
- **Works under any URL path.** The UI uses relative links. For reverse proxies, set `OMNARR_BASE_PATH`.
- **Settings → Password** sets or changes the sign-in password, and changing it signs out other browsers.
  In the add-on, the direct-access password can only be set from inside Home Assistant.
- **Komga:** each book is now its own entry (grouped by series) with its own cover, instead of one entry per series.
- **Cleaner titles.** Nested series names in brackets are stripped, e.g. "The Sworn Sword (A Game of Thrones) (The Hedge Knight…)".
- **No stale pages after upgrades.** Browsers now re-check the UI files on each load.

## 0.1.0 — 2026-10-03

The first public release.

- One search index across Calibre, Audiobookshelf, Storyteller, BookBridge, Komga,
  Jellyfin, Sonarr, Radarr, RomM and Stash.
- Copies of a work are grouped together: ebook, audiobook and read-along form one book,
  with linked screen adaptations, series and shared universes.
- Live details and actions: episodes, downloads, search and monitor, all recorded in an audit log.
- Requests through Seerr, Shelfmark and ROMarr. Wanted books are re-searched until found,
  and "Search harder" goes through Prowlarr.
- Video plays in the browser through Jellyfin, and audiobooks through Audiobookshelf.
  Progress is written back to the owning app.
- An optional private section, PIN-locked and off by default.
- A first-run setup screen. App connections are stored in the database, and each one can be tested.
  Audiobookshelf, Komga and Stash connect over their APIs.
