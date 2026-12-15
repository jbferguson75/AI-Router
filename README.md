# AI Router

AI Router is a local Streamlit app for document search and chat with Ollama. It also runs photo,
email, and document organizers, prepares a daily briefing, and runs photo maintenance tools on demand.
Cloud routing can send approved prompts and document context to OpenAI.

## Requirements

- macOS, Linux, or Windows
- Python 3.11
- [Ollama](https://ollama.com/download) installed and running
- The Ollama models `qwen2.5:3b` and `nomic-embed-text`
- An OpenAI API key only if you plan to use cloud routes

## Install

Clone the repository into a folder named `ai-router` and run the installer for your operating system.

### macOS and Linux

```bash
git clone https://github.com/jbferguson75/AI-Router.git ai-router
cd ai-router
./install.sh
```

### Windows

In PowerShell, run:

```powershell
git clone https://github.com/jbferguson75/AI-Router.git ai-router
cd ai-router
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

The installer creates a local `.venv`, installs the pinned runtime dependencies from `requirements-lock.txt`, creates `.env` from `.env.example` if needed, and creates the `documents/` folder. It does not install Ollama or overwrite an existing `.env`.

If the Ollama service is running, the installer offers to download the two required models. You can decline and pull them later:

```bash
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
```

If Ollama is not installed or running, install/open Ollama and run those commands before starting AI Router.

## Choose Ollama models

You can use other models supported by Ollama. Set the model names for each role in `config.py`: `CHAT_MODEL`, `EMBED_MODEL`, `ROUTER_MODEL`, `EVALUATOR_MODEL`, `MEMORY_EXTRACTOR_MODEL`, and `MEMORY_SCORER_MODEL`. Pull each selected model with `ollama pull <model-name>` before running the app. Choose an embedding model for `EMBED_MODEL` and chat-capable models for the other roles. The installer only pulls the default models listed above.

## Configure

Edit `.env` and set `OPENAI_API_KEY` if you want cloud routing:

```dotenv
OPENAI_API_KEY=your-api-key
```

Local document search and answers use Ollama. Requests sent to OpenAI require the app's privacy review and explicit approval. Keep `.env` private; it is excluded from Git.

Add your own `.txt`, `.md`, `.pdf`, `.docx`, `.pptx`, or `.xlsx` files under `documents/`. The watcher indexes new and changed files automatically. The documents and Chroma database stay on the local machine and are excluded from Git.

Conversations are saved in a local SQLite database. Use the sidebar to create, select, rename, and delete conversations. Conversation history and pending OpenAI approval requests stay on this computer and are excluded from Git.

## Run

From the project directory, start the app using the command for your operating system:

```bash
./.venv/bin/python run_app.py
```

On Windows PowerShell:

```powershell
.\.venv\Scripts\python.exe .\run_app.py
```

Open [http://localhost:8501](http://localhost:8501). The launcher binds the app to the local
computer and starts the document watcher and local agent worker. Stop it with Ctrl+C in the terminal.

| Page | Workflow |
| --- | --- |
| **Chat** | Search indexed documents, ask questions, and manage saved conversations. |
| **Agents** | Create and configure photo, email, and document organizers or a daily planner. |
| **Agent Status** | See queued work, reviews, and failures. Start, stop, configure, or delete agents. |
| **Today** | View appointments and items that need attention, then check them off. |
| **Tools** | Run a one-off photo scan, repair, or metadata update. |

Open **Agent Status** in the sidebar to see enabled and paused agents, check active work and errors,
start or stop an agent, or jump to its settings. Stopping an agent pauses new jobs. An active job
can finish. Use **Refresh status** for the current worker and job status.

To remove an agent, select **Delete agent** on **Agent Status** or in the agent’s **Settings**.
Confirm with **Permanently delete agent**. This removes the agent’s local settings and history,
including its saved mailbox connection or planner checklist where applicable. The shared People
gallery, location lookup, and completed photo history are available to the remaining photo agents. If a job is running,
pause the agent in **Settings**, wait for that job to finish, and try again.

### Access AI Router over Tailscale

With AI Router running on the host, use Tailscale Serve to create a private HTTPS address.
On Windows, run this from an administrator PowerShell terminal:

```powershell
tailscale serve --bg --https=8501 http://127.0.0.1:8501
tailscale serve status
```

Open the HTTPS address shown by Serve from a device connected to your tailnet. Folder pickers,
local models, and Tools jobs operate on the computer running AI Router.

## Photo organizer

The local agent worker starts with `run_app.py` and monitors enabled photo organizers while
AI Router is running. Install the optional photo dependencies and download the two face models once.
The download command verifies both model checksums, and photo processing runs locally afterward.

Run these commands in PowerShell on Windows.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-photo.txt
.\.venv\Scripts\python.exe .\photo_faces.py
.\.venv\Scripts\python.exe .\run_app.py
```

On macOS or Linux, use `./.venv/bin/python` for the same commands.

1. Open **Agents → Photos**. Use **Browse** to choose an existing input folder and a separate output
   folder on the computer running AI Router, or type the paths. Select **Create Agent** to start
   monitoring and automatically sort clear matches. The worker scans the input folder recursively.
2. In **Review**, choose an existing name for a numbered face or type a new name and press Enter.
   **Save** records the names and location and adds a reference for each face you explicitly name.
   Use **Additional people** to tag people without a numbered face box, and **Location** to enter
   or correct a city or place. If the photo has GPS, saving an edited location teaches every photo
   agent the place. Photos within 250 meters use the nearest saved place before the built-in city lookup.
   The first GPS-tagged photo with no match goes to **Review**. Nearby photos wait for you to name the
   location, then resume processing. Photos without GPS can still be labeled by hand in **Review**.
   New references recheck photos awaiting face identification. With automatic sorting enabled, photos
   that now have confident face matches and meet the other sorting rules leave the review queue.
   You can also enroll single-face reference photos directly under **People**. All photo agents share
   the people, face references, and learned places stored in the local database.

   In **People**, use **Add aliases** for alternate names that share the same face references.
   Either name can be used in **Review**. For duplicate records, choose the person to keep
   and the record to combine in **Merge people**, then confirm. For names with no effective date,
   changes to the preferred name can consolidate verified People entries. See **Activity** for
   those folder updates. Use **Name changes by photo date** to keep names tied to when photos were
   taken, or [**Rename a person**](#correct-a-persons-name) to fix a spelling in existing tags.
3. To include model-generated **Descriptive tags** in metadata, enable visual tags in the creation
   form or **Settings** and enter a local Ollama vision model. Vision analysis is off by default.
   It applies to photos discovered after you enable it. Turn off automatic sorting in **Settings**
   to review every photo before saving.
4. Originals are kept by default. To recycle originals, check **Recycle originals after verifying
   their copies** when creating the agent or in **Settings**, then confirm. The worker verifies the
   organized file, links, and tags before recycling the corresponding source. OneDrive can sync removals
   across devices. Use **Activity** to inspect output paths or retry failed jobs.

The agent recognizes JPG, PNG, WebP, BMP, TIFF, HEIC, and HEIF files up to 64 MiB. Each year has `Locations`,
`People`, and `Videos` folders. For photos, the organizer uses the capture year from metadata and falls
back to the original file’s Date modified. New archive copies preserve the original’s Date modified,
including when converting HEIC or HEIF to JPEG. For videos, the organizer falls back to the original
file’s creation year when available.
HEIC and HEIF inputs are exported as JPEGs using `pillow-heif`. The organizer verifies the capture
date and GPS metadata on the final JPEG and always keeps the original HEIC or HEIF file. For a
multi-image input, it exports the primary image and keeps the full original.
New exports keep the original filename, including its capitalization. HEIC and HEIF conversions
use the original name with a `.jpg` extension. The organizer adds a suffix only when a different
file already uses the name in a destination folder.

Photo copies go in a location folder such as `2008/Locations/Denver, Colorado`. Photos with missing
GPS or no nearby match go in `2008/Locations/Unknown`, unless you enter a place in **Review**.
The organizer looks up the nearest listed city or town within 25 km offline using data from
[GeoNames](https://www.geonames.org/export/). Locations use the full state name in the United States
and the full country name elsewhere. A person's folder, such as `2008/People/Maya`, contains hard
links to their photos in `Locations` for local output folders. In a Windows OneDrive output, the
agent creates a local `.lnk` with a relative target and an online `.url` when the photo's cloud URL
is available. Only `Locations` stores the photo itself.

If Windows does not expose OneDrive web URLs, connect the sync root once with read-only Microsoft
Graph access. In Microsoft Entra, use an app registration supporting your account type, enable
public client flows, and grant the Microsoft Graph delegated `Files.Read` permission. Run:

```powershell
.\.venv\Scripts\python.exe .\onedrive_access.py --root "$env:OneDrive" --connect "YOUR-CLIENT-ID"
```

Sign in with the account for that local sync root. This queues conversion for its photo agents and
lets new `.url` shortcuts complete once their photos have synced. Use the same command without
`--connect` to run another conversion pass. The worker removes existing People links or verified
identical People copies only after it verifies both shortcuts. **Activity** lists pending URLs and
unmatched entries. The OneDrive web address uses the photo's existing permissions.

Copies can have separate keywords such as **Denver**, **Colorado**, and **Maya**, plus optional
visual tags. The folder labels **Locations** and **People** are excluded. The organizer embeds XMP
keywords in JPEG, TIFF, PNG, and WebP without re-encoding their pixels. Look for the keywords in
**Properties → Details → Tags** in Windows File Explorer. Support for PNG and WebP depends on the
installed Windows image handlers. BMP copies with tags use `.xmp` sidecars.

Videos go in their capture year's `Videos` folder. The organizer keeps the originals.
Videos without usable GPS data are copied byte for byte. If a GPS location resolves to a nearby
city, the organizer uses ExifTool to embed separate city and full state or country XMP keywords
in MP4, MOV, M4V, 3GP, and 3G2 copies without re-encoding. Other recognized video formats are
copied as-is. Install [ExifTool](https://exiftool.org/install.html) on `PATH`, or on Windows place
the portable `exiftool.exe` and its accompanying `exiftool_files` folder in
`agent_data/tools/exiftool/`. Copy and tagging details appear in **Activity**.

The worker records completed photo and video files in a shared SQLite history keyed by the source
path and organized archive. Deleting a photo organizer removes its job queue. Its completed file
records carry forward to other photo organizers using the same archive. For example, after using
separate agents to process yearly OneDrive folders, create one agent pointing to their parent
folder and use the same organized archive. Files with the same recorded size and modification time
can be skipped without opening their contents, including cloud-only originals. Worker scans and
history rebuilds clear queued jobs that match the shared history as a batch. The photo agent shows
**Already recorded** next to **Completed** for files in its input folder recorded by another agent
or a history rebuild.

To rescan photos with the same organizer, open **Settings**, select **Reset processing history**,
and confirm with **Clear photo history**. This clears that organizer’s jobs and pending reviews and
the shared processing history for its input folder and subfolders in that archive.
Sorting the same photos again can create duplicate copies in the output folder.

### Use different names before and after a date

In **Agents → Photos → People**, select the person and open **Name changes by photo date**.
Enter the earlier name, the new name, and the effective date of the change. Both names share face
references. Each new export uses the name in effect on the capture date for its People folder and
main tag, and adds applicable earlier names as searchable tags. Photos from a single year can appear
under different People names. The organizer uses the file’s Date modified when capture metadata is
unavailable. Saved year rules start on January 1 of that year. Select a saved change to move it to the
actual date. These rules apply to future exports.

## Tools

Open **Tools** in the sidebar and select a workload. A tool runs when you submit it and uses the
local worker. Enabled organizers continue to handle their own watched folders.

| Tool | When to use it |
| --- | --- |
| [**Photo deletion review**](#review-photos-for-deletion) | Find duplicates or potential throwaways and approve each recycle decision. |
| [**Photo location review**](#review-photo-locations) | Confirm or correct unknown and custom locations, including batches at the same saved place. |
| [**Rebuild People shortcuts**](#rebuild-people-shortcuts-on-another-windows-computer) | Restore relative Windows shortcuts on a computer with a synced archive. |
| [**Rename a person**](#correct-a-persons-name) | Fix a person’s spelling in an existing folder and update shared face labels. |
| [**Backfill People names**](#backfill-people-names-by-capture-date) | Preview and apply a dated name history to organized photos. |
| [**Generate photo tags**](#tag-a-photo-backlog-on-demand) | Add local model-generated descriptive tags to photos in a folder. |
| [**Rebuild photo processing history**](#restore-photo-processing-history) | Recover missing history from source and organized filenames without opening photos. |

The status panel reports the current phase and shows counts or a progress bar as work is completed.
Use **Refresh status** to reload review queues, results, or retry controls. Settings, work queues,
and decision history are stored locally in SQLite under `agent_data/`.

### Rebuild People shortcuts on another Windows computer

On the Windows computer that needs the shortcuts, open **Tools → Rebuild People shortcuts**.
Select the local OneDrive archive folder, or one year with `People` and `Locations` folders.
The tool uses synced AI Router `.url` shortcuts, verified People copies, and photo tags matching existing
People folder names.
It writes verified relative `.lnk` shortcuts locally and leaves the photos and `.url` files in place.
Reading photo tags can cause OneDrive to download cloud-only photos.

When using AI Router over Tailscale, the Tools page runs on the AI Router host. To build shortcuts on
a different Windows computer, run this from an AI Router checkout with its photo dependencies:

```powershell
.\.venv\Scripts\python.exe .\rebuild_people_shortcuts.py "C:\Path\To\Synced Photos"
```

### Correct a person’s name

Open **Tools → Rename a person**. Select an archive, year, or other folder and enter the current and
corrected names. The tool retags matching photos in the selected folder and its subfolders and
renames or consolidates People folders when you select an archive or year. Existing People
shortcuts keep pointing to the photos. Both names must belong to the same person if you enable
**Merge face references if the corrected name already exists**.

The shared face gallery immediately uses the corrected name across all photo agents. The old
spelling resolves to that person when reading prior records. New exports use the corrected tag.

### Backfill People names by capture date

For photos already organized, use **Tools → Backfill People names**. Select the person and the
archive, year, or location folder, then select **Preview changes**. For each matched photo with no
capture date, confirm or edit its suggested Date modified, or skip it. The preview lists the current
and proposed person tags and People shortcut paths. **Apply previewed changes** writes the tags and relocates the
verified People entries. The full photos stay in their existing Locations folders, and the tool uses
the saved name history without editing it.

### Review photos for deletion

Open **Tools → Photo deletion review**. Choose a folder on the AI Router computer, then select
**Scan for deletion proposals**. Each run scans the selected folder and its subfolders once.
Choose an entire library or a year folder to review that portion of an organized archive.
It can propose exact duplicates and likely near-duplicates for side-by-side review. Enter a local
Ollama vision model to look for obvious technical problems and likely temporary captures, such as
routine screenshots, price checks, directions, and one-off reference photos. A temporary suggestion
shows two clues from the image. The model is prompted to keep potentially valuable material and
uses visible content regardless of the photo's age. It can use existing keywords for context and
works independently of the visual tag setting.
Select **Refresh status** while the worker checks the photos.

Choose **Results for folder**, then select a proposal. **Keep** remembers the decision for the same
file contents when you scan that folder again. Enable **Recheck kept photos** to revisit those decisions.
**Recycle** asks for confirmation before sending the selected photo to the Recycle Bin. For a photo
in an organized `Locations` folder, it also recycles its verified `People` links. Earlier photo
organizer proposals appear under **Earlier photo organizer reviews**.
Review failed actions in **Recycle activity** and use **Retry recycle** to resume them.

### Review photo locations

Open **Tools → Photo location review** and select a folder to scan once, including its subfolders.
Review photos with unknown or custom locations. Confirm the suggested location or save a correction.
Corrections to custom GPS locations update the existing shared lookup for all photo agents.
Pending photos that match the same place within 250 meters use the new name. A saved correction
updates the photo’s location tags and moves an organized copy to its corrected `Locations` folder
within the same year. The worker verifies and updates any People shortcuts and hard links. When an
existing OneDrive shortcut needs a new URL, the previous copy stays available until OneDrive can
return a verified URL for the updated photo. Use **Saved corrections** to check progress or retry.
Photos outside an organized year folder receive the corrected tags in their current folder.
For BMP, HEIC, and HEIF files, location keywords are saved in an XMP sidecar.
To update matching photos in one pass, check **Apply to all unreviewed photos at this custom location**
before selecting **Save correction**. The batch includes the matching photos in the current folder
scan’s review queue, identified by the same saved GPS place entry.

### Tag a photo backlog on demand

Open **Tools → Generate photo tags**. Select a folder and enter the name of a local Ollama vision
model. The tool reads the folder and its subfolders and adds descriptive keywords to JPEG, PNG,
TIFF, and WebP photos in place. For an organized library, it tags the Locations photos and preserves
their People entries, existing keywords, GPS, and capture dates. It skips unchanged photos already processed by the same model unless you check
**Recheck photos already processed by this model**.

From the project directory in PowerShell, run:

```powershell
.\.venv\Scripts\python.exe .\photo_backlog.py "C:\Photos\Backlog" --model gemma3:latest --limit 5
```

The command tags JPEG, TIFF, PNG, and WebP files directly in the selected folder. It adds embedded
keywords while keeping existing metadata, and it remembers processed files for later runs. Omit
`--limit` to process all remaining files in that folder. Use `--output "C:\Photos\Tagged"` to write
tagged copies to a separate folder. The command skips files with hard links during in-place updates
to preserve those links. It can read those files when you specify `--output`.

On macOS or Linux, use `./.venv/bin/python photo_backlog.py` with the same arguments.

### Restore photo processing history

Open **Tools → Rebuild photo processing history**. Choose the originals folder and the organized
archive you plan to use with the photo agent. Select **Preview filename matches**, then **Save
matched history** if the folder choices and matches are right. The tool lists filenames and reads
file properties. It uses uniquely matching names, including supported HEIC-to-JPEG conversions
and older job-suffixed names. Photos with ambiguous names stay eligible for normal processing.
When names repeat across years, preview one source year folder at a time and enter its **Archive
year** to narrow the match. Saved matches record the original file’s current size and modification
time. An edited original remains eligible for processing.

## Email organizer

Open **Agents → Email** and create an organizer for each Outlook.com, Gmail, or IMAP account.
Choose how far back to review existing Inbox mail. A window of zero starts with new mail.
The worker keeps mailbox cursors and results in SQLite and resumes them after a restart.

### Connect Outlook.com

Register a [Microsoft app](https://learn.microsoft.com/graph/auth-register-app-v2) that accepts
personal Microsoft accounts. Under **Authentication**, add the mobile and desktop platform with
the redirect URI `http://localhost`. Under **API permissions**, add delegated Microsoft Graph
`User.Read` and `Mail.ReadWrite`. Copy the application's client ID.

On the computer running AI Router, open PowerShell in this repository and use the agent's
connection ID and your Microsoft client ID.

```powershell
.\.venv\Scripts\python.exe .\mail_oauth.py AGENT_ID --outlook-client-id CLIENT_ID
```

### Connect Gmail

Enable the Gmail API in your Google Cloud project, configure OAuth consent for your Google
account, and create a [Desktop app OAuth client](https://developers.google.com/identity/protocols/oauth2/native-app).
Download its client JSON. If the consent configuration is in **Testing**, add your Gmail
address as a test user and plan to reconnect when the refresh token expires.
[Google’s refresh-token rules](https://developers.google.com/identity/protocols/oauth2#expiration)

```powershell
.\.venv\Scripts\python.exe .\mail_oauth.py AGENT_ID --gmail-client-json "C:\path\to\client.json"
```

The Outlook.com and Gmail commands open a local browser for provider consent.

### Connect an IMAP mailbox

Choose **IMAP** when creating the agent. Find your provider's TLS IMAP hostname, port
(usually 993), and username. If your provider issues app passwords, generate one for AI Router.
Run the command in a local terminal. It prompts for the password without echoing it.

```powershell
.\.venv\Scripts\python.exe .\mail_oauth.py AGENT_ID --imap-host imap.example.com --imap-user "you@example.com"
```

Add `--imap-port PORT` for a custom TLS port. IMAP monitors INBOX and uses the server's
`UID MOVE` feature to file messages or move them to Trash. Preview, review, and local
`.eml` export also work on servers that lack MOVE.

Refresh the connection in the app after setup. Keep the downloaded Gmail client JSON and the
app's ignored `agent_data/` directory private. When reaching AI Router over Tailscale, its
existing access rules also govern the email pages.

### Review and file messages

- **Action needed** surfaces flagged, starred, or actionable messages. A configured local Ollama
  text model can suggest actions and cite explicit deadlines and evidence. Set the model for each
  organizer in **Settings**.
- **Review** lets you keep, archive, file, save, or move a message to Trash or Deleted Items.
  Outlook and IMAP file to folders, while Gmail adds a label and archives the message.
  Configure an export folder to save an additional local `.eml` copy.
- **Unsubscribe** groups candidates by mailing list. Open the original message and unsubscribe
  using your mail client, then mark the list reviewed in AI Router.

Rules use the first match, in the form `field | match | action`. Use `sender` with an exact
address or domain, `subject` with a substring, or `list` with the mailing list ID shown in Review.
The `file` action takes a fourth field for the destination.

```text
sender | example.com | file | Receipts
subject | payment due | action
subject | monthly statement | save
list | <weekly.example.com> | unsubscribe
```

Organizers start in preview mode. If you enable automatic filing rules, archive, file, save,
and export rules can run automatically. Trash, unsubscribe, and model-suggested actions remain
in review. The app stores a short triage summary in SQLite and saves a full message only when
an export is approved or requested by an enabled export rule.

## Daily planner

Open **Today** or **Agents → Daily planner** to create a planner. Set the time zone and the
time you want the briefing to be ready. While AI Router is running, the worker generates one
briefing per local day and shows a reminder in the app. If AI Router starts after the scheduled
time, it prepares that day's briefing on startup. Use **Refresh today's list** to update the calendar.

The list shows today's appointments, email in **Action needed**, and photos and documents
waiting for review or retry. The attention sections show the current queues when you open
or refresh the page.
Checking an item off hides it from today's list. The original appointment, message, or photo
stays in its own organizer or calendar.

### Include appointments

Connect or reconnect an Outlook.com or Gmail organizer with the same [mailbox command](#email-organizer)
and add `--include-calendar`. The daily planner reads the connected account's primary calendar.

- For Outlook.com, add delegated Microsoft Graph `Calendars.ReadBasic` to the app registration.
- For Gmail, enable the Google Calendar API in the Google Cloud project and allow
  `https://www.googleapis.com/auth/calendar.events.owned.readonly` in its OAuth consent configuration.

Under the planner's **Settings**, select which calendars and organizers to include.
Calendar access is read-only and requires provider consent.

## Document organizer

Open **Agents → Documents** and choose a watched folder and an organized folder. The worker scans
the watched folder and its subfolders. It excludes the organized folder if you put it inside the
watched folder. Enter any other exempt subfolders, one per line, by relative or absolute path.
Exemptions cover everything inside those folders.

Edit categories, exemptions, and filing rules in **Settings**. Each category is a subfolder under
the organized folder. Rules use `filename | keyword | category` or `text | keyword | category`.
The first match wins. An optional local Ollama text model can suggest a category for files that
miss every rule. Set a fallback category or leave it blank to send unmatched documents to
**Review**. Turn off automatic moving to approve each move yourself.

The organizer reads PDFs with searchable text, Word, Excel and PowerPoint documents in modern
Office formats, and TXT, Markdown, CSV, TSV, and log files. Older Office files, RTF, and
OpenDocument files can be sorted by filename or reviewed. Classification samples part of the
document.

A completed move leaves the document in the organized folder. The worker verifies the contents
at the destination before removing the source, handles name collisions by adding a suffix, and
records the move in SQLite so retries can recover an interrupted move.

### Undo a move

In **Activity**, select **Undo move** beside a completed move. The worker checks the organized
file against the recorded contents and requires the original path to be free. It verifies the
restored file before removing the organized copy. The organizer keeps the restored document
in the watched folder while its contents stay the same.

### Classify scanned PDFs with OCR

Install the optional OCR dependencies and verified English language data using the app's
Python environment.

```powershell
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-ocr.txt
.\.venv\Scripts\python.exe .\document_ocr.py
```

Enable **Read scanned PDFs with OCR** in the organizer settings. When a content rule or model
needs text from a PDF with no selectable text, the worker reads up to the first three pages
with local English OCR. The recognized text is used for classification.

## Development

Install development tools into the environment created by the installer and run the offline test suite:

```bash
./.venv/bin/python -m pip install -r requirements-dev.txt
./.venv/bin/python -m pytest -q
```

On Windows PowerShell:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Tests use a fake in-memory Chroma database and mock model/API calls; they do not need Ollama or an OpenAI key.

## Configuration

Application models, routing thresholds, and behavior switches are in `config.py`. Runtime dependencies are listed in `requirements.txt`; `requirements-lock.txt` pins the resolved versions used by both installers. The lock excludes `uvloop` on Windows, where it is not supported. Regenerate the lock when changing runtime dependencies, then validate installation on Python 3.11 for macOS, Linux, and Windows.
