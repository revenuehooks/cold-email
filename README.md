# Cold email

Sends a few careful emails a day from your own Gmail, and only the ones you've read and approved. It stops writing to anyone who answers.

- **You approve every email.** It shows each one in full, and nothing is sent until you type "approve".
- **It reads replies before each send.** An answer, a "stop" or a bounce calls off the follow-up. If it can't read your replies, it sends nothing.
- **"Stop" is for good.** Every email says how to opt out and carries your name and postal address.
- **It goes slowly.** 5 emails a day at first and never more than 10, with gaps between, from 9 to 4, Monday to Friday, on the reader's clock.
- **It never sends twice.** If it can't tell whether an email went, it leaves it.
- **It protects your mailbox.** Too many bad addresses, or a warning from Google, and it rests for 14 days.
- **No tracking.** Plain text, with no hidden links or pictures.

It's free, and works on Mac, Windows and Linux. It only works with Gmail and Google Workspace, not Outlook, Yahoo or others.

Using an AI assistant, such as GitHub Copilot? Open this folder in it and say: "Read AGENTS.md and help me set this up." You still type your password and "approve" yourself.

## Set it up

You need [Python](https://www.python.org/downloads/) 3.11 or newer. To check, type `python3 --version` in a terminal, or `py --version` on Windows. If you install it on a Mac, then open **Applications**, the Python folder, and double-click **Install Certificates.command**.

1. On this page, press **Code**, then **Download ZIP**, and unzip it.
2. Open a terminal in that folder. On a Mac, right-click the folder and choose **New Terminal at Folder**. On Windows, open the folder, right-click an empty space and choose **Open in Terminal**. Type every command below there.
3. Install what it needs.

   Mac or Linux:

   ```
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

   On Ubuntu or Debian, if the first line fails, run `sudo apt install python3-venv` and try again.

   Windows:

   ```
   py -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

On Windows, write `.venv\Scripts\python` wherever you see `python` below. On a Mac, run `source .venv/bin/activate` again each time you open a new terminal.

4. Turn on [2-Step Verification](https://myaccount.google.com/security) for your Google account, then make an [app password](https://myaccount.google.com/apppasswords). It's 16 letters, and you can cancel it at any time. Never use your normal password.
5. Connect your Gmail:

   ```
   python cold_email.py setup
   ```

   It asks for your address, your name, your postal address and the app password. The password doesn't show as you type or paste it. It asks each time it needs it, and never saves it.

## Use it

1. In this folder, make a copy of the `example` folder and call it `my-campaign`. Change the words in `campaign.toml` with a plain text editor, and the list in `people.csv` with any spreadsheet. Keep the columns `name`, `email` and `note`. Save the list as `people.csv` in the same folder: in Excel, save as **CSV UTF-8**. In Numbers, use **File > Export To > CSV**. In Google Sheets, use **File > Download > CSV**.
2. Read what would go out: `python cold_email.py preview my-campaign`
3. Send the first one to yourself: `python cold_email.py test my-campaign`
4. Approve them: `python cold_email.py approve my-campaign`. It asks you to type `approve`.
5. Start sending: `python cold_email.py run`

Emails only go out while `run` is open and your computer is awake. Press Ctrl+C to stop, and run it again to carry on.

| Command | What it does |
|---|---|
| `python cold_email.py status` | How it's going, and who answered |
| `python cold_email.py stop name@business.com` | Never write to someone again |
| `python cold_email.py pause` / `resume` | Hold the campaigns approved so far, or carry on |

## Good to know

- The tests use a pretend Gmail. This version hasn't sent real email yet, so try it first with a second address of your own.
- A campaign has one time zone and up to 50 people. For readers in another time zone, make another campaign.
- You can write in any language. The line about replying "stop" is always in English, so if you write in another language, say the same in your own words at the end of `body`.
- You are the sender. Some countries only allow cold email with consent, or only to companies. Check the rules where your readers are.
- To spot replies, it looks at four header lines of new mail (from, subject and two that link replies together). It looks in spam and trash too. It opens only messages that look like answers, bounces, or notices from Google.
- Keep `cold-email.db`. It remembers who said stop. If you download a newer version, stop `run`, then copy every file whose name starts with `cold-email.db` into the new folder, or it will forget them. It holds names and addresses, so don't share it.

## Tests

`python -m pip install -r requirements-dev.txt`, then `python -m pytest`. They use pretend services, so they cost nothing and send nothing.

## Licence

[MIT](LICENSE). Free to use, change and share, with no warranty.

Made by [Revenue Hooks](https://revenuehooks.com).
