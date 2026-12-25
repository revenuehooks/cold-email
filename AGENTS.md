# Guide for AI assistants

This tool sends a few cold emails a day from the person's own Gmail or Google Workspace. A person approves every email first. It is a Python command line program. It does not work with Outlook, Yahoo or other mail.

## Never do these

- Never type `approve` for the person, or send it to the program in any way. They must read the emails and type it.
- Never ask for, type, print or save the app password. Never put it in a file, a command, the chat or `GMAIL_APP_PASSWORD`.
- Never run `setup`, `test`, `approve` or `run`. The person runs these in their own terminal. Tell them the exact command.
- Never send real email to check your work. `cold_email.py test` sends a REAL email. The safe tests are `python -m pytest`.
- Never remove or weaken the opt-out line, the postal address, the daily limit, the gaps, the working hours, the rests or the reply checks.
- Never invent facts about a business in a note. Ask the person.
- Never delete, edit or move `cold-email.db` or files starting with that name. They remember who said stop.
- Never commit `*.db` files, contact lists or the person's campaign folder. Never use `git add -f`.

## Set up

Run each command in the folder that holds `cold_email.py`. Run them one at a time.

Mac or Linux:

1. `python3 --version` must say 3.11 or newer.
2. `python3 -m venv .venv`
3. `.venv/bin/python -m pip install -r requirements.txt`

Windows:

1. `py --version` must say 3.11 or newer.
2. `py -m venv .venv`
3. `.venv\Scripts\python -m pip install -r requirements.txt`

Then the person makes an app password at https://myaccount.google.com/apppasswords. They need 2-Step Verification on first.

## Run

These commands are for Mac and Linux. On Windows, write `.venv\Scripts\python` in place of `.venv/bin/python`.

| Step | Command | Who runs it |
|---|---|---|
| 1. Connect Gmail | `.venv/bin/python cold_email.py setup` | The person |
| 2. Copy the example, Mac or Linux | `cp -R example my-campaign` | You |
| 2. Copy the example, Windows | `xcopy example my-campaign /E /I` | You |
| 3. Edit the two files in `my-campaign` | See below | You, with facts from the person |
| 4. Show every email, sending nothing | `.venv/bin/python cold_email.py preview my-campaign` | You |
| 5. Send the first one to themselves | `.venv/bin/python cold_email.py test my-campaign` | The person |
| 6. Read and approve | `.venv/bin/python cold_email.py approve my-campaign` | The person |
| 7. Send, a few a day | `.venv/bin/python cold_email.py run` | The person |

Step 4 only works after step 1. In step 4, fix every line that says `Fix first`. Step 7 must stay open. Ctrl+C stops it.

You may run these when the person asks:

- `.venv/bin/python cold_email.py status` shows progress and answers.
- `.venv/bin/python cold_email.py stop name@business.com` means never write to that address again. It can't be undone.
- `.venv/bin/python cold_email.py pause` holds the campaigns approved so far.
- `.venv/bin/python cold_email.py resume` lets them carry on.

## campaign.toml

```toml
title = "Spring"
timezone = "Asia/Tokyo"
subject = "a question about {business}"

body = """
Hi,

{note}

Who looks after bookings at {business}?
"""

follow = """
Hi,

Did my note reach the right person?
"""
```

- Save it as UTF-8 text. Use straight quotes.
- `title` is only for the person. Readers never see it.
- `timezone` is where the readers are. Use a name from https://en.wikipedia.org/wiki/List_of_tz_database_time_zones. One campaign has one time zone.
- `subject` has at most 120 characters. It can't start with `Re:` or `Fwd:`.
- `body` has at most 200 words and 3000 characters.
- `follow` is sent once, 4 days later, if there is no answer. Use `follow = ""` for none.
- `{business}` becomes the name in `people.csv`. `{note}` becomes the note. Nothing else goes in curly brackets.
- Add no other settings. Do not write a signature: the name, postal address and opt-out line are added to every email.
- The opt-out line is in English. For another language, also say it in that language at the end of `body`.

## people.csv

```csv
name,email,note
Corner Cafe,hello@corner-cafe.example,"I liked your menu, and the eggs."
```

- The first line must name the columns. `name` and `email` are required. `note` is needed if the email uses `{note}`.
- Put straight double quotes round a note that has a comma in it.
- Save it as UTF-8. Commas, semicolons and tabs all work.
- At most 50 people. A note has one line and at most 400 characters.

## Tests

They use a pretend Gmail and send nothing. Run them after any change to the code. All must pass.

1. `.venv/bin/python -m pip install -r requirements-dev.txt`
2. `.venv/bin/python -m pytest`

## Common errors

| What you see | What to do |
|---|---|
| `This needs Python 3.11 or newer`, or pip finds no matching version | Install Python from python.org. Delete `.venv`. Set up again. |
| `py` is not recognized | Try `python -m venv .venv`. If that fails too, install Python from python.org. |
| `ensurepip is not available` | On Ubuntu or Debian: `sudo apt install python3-venv` |
| `No module named` sqlalchemy or pydantic | Use the Python inside `.venv`, as shown above. |
| `No module named pytest` | Install `requirements-dev.txt`. |
| `Run this first` | The person runs `setup`. |
| `That isn't an app password` | It is 16 letters from Google, not the normal password. On Windows, paste with a right-click. |
| `Google didn't accept that` | Check the address, make a new app password, and check 2-Step Verification is on. At a company, the administrator may block app passwords or IMAP. |
| `Install Certificates.command` | On a Mac, the person double-clicks it in Applications, inside the Python folder. |
| `Couldn't reach Gmail` | Check the internet connection. Try again in a few minutes. |
| `Can't find` a file | Check the folder name. The list must be called `people.csv`. Numbers and Google Sheets must export it as CSV. Put quotes round a name with spaces. On Windows, check it isn't really `campaign.toml.txt`. |
| `Can't open` a file | Close it in Excel. |
| `isn't saved as UTF-8` | In Excel, save as CSV UTF-8. |
| `must name its columns` | The first line must be `name,email,note`. |
| `has too many columns` | Put straight quotes round the note. |
| `can't be read` for campaign.toml | Use straight quotes. Close every `"""`. |
| `Extra inputs are not permitted` | Remove or correct the setting it names. |
| `A person has to read these`, or `needs a person` | The person runs the command in an ordinary terminal. In Git Bash, use PowerShell instead. |
| `run` is open and nothing is sent | It sends from 9 to 4, Monday to Friday, on the reader's clock. Run `status`. |

## The code

- `cold_email.py` has the commands.
- `engine.py` has the rules and limits.
- `gmail.py` talks to Google.
- `store.py` is the database.
