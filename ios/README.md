# Assistant for iPhone (Duo) and Apple Watch

The dashboard on your phone and wrist, built for yourself in Xcode. Nothing
changes on the server: the apps use the page and JSON API it already has.

- **iPhone**: the dashboard's own page, so everything in it works and new
  features show up without a new build. `Web/companion.css` and `companion.js`
  are laid over it: a column on each side of the fold when the Duo is open, one
  column when it's closed or on another iPhone. Links open in their own apps;
  Google sign-in opens in Safari (Google refuses it inside an app).
- **Watch**: a native app. Login codes, what's next today and tomorrow, to-dos
  (check off, add by dictation) and checklists.

The watch can't join a tailnet, so it asks the iPhone, which asks the dashboard.
The iPhone has to be near, with Tailscale on; the app needn't be open. Out of
reach, the watch shows the last it saw, with its time.

## Building it

On a Mac with **Xcode 27.1 or later**. (With an earlier one the app runs on the
Duo but doesn't fill the open screen.)

1. `cp Local.example.xcconfig Local.xcconfig`, and fill in a bundle ID of your
   own and your team ID. Git ignores that file.
2. `open GmailAssist.xcodeproj`. If Xcode lacks the iOS or watchOS platform, it
   offers to download it.
3. On the iPhone and the watch: Settings > Privacy & Security > Developer Mode.
4. Connect the iPhone, choose the **Assistant** scheme and your iPhone, and Run.
   The watch app is inside it. If it doesn't appear on the watch by itself,
   install it from the Watch app on the iPhone, or run the **AssistantWatch**
   scheme on the watch.
5. With Tailscale on, on the iPhone, open Assistant and type the dashboard's
   address: `host.tailnet.ts.net`, as shown by `tailscale serve status`.

Signed with a paid developer membership it runs for a year, then needs building
again; with a free Apple ID, 7 days.

## Tests

`swift test` here tests `Shared/` (what the watch shows, and the API calls), on
Linux too. `DASHBOARD=http://127.0.0.1:8090 swift test` also reads from a
running dashboard, changing nothing.
