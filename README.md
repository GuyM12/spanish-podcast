# Nightly lesson generator

Every night this reads your word slice from the sheet, has Claude write a Hebrew/Argentine-Spanish lesson,
voices it with Azure (he-IL + es-AR voices), and publishes four episodes (10, 20, 40, 60 minutes) to a private
podcast feed that plays in Apple Podcasts and CarPlay. It runs in the cloud (GitHub Actions), so your computer
does not need to be on.

## 0. Try it first, no keys needed
Needs Python 3.10+ and ffmpeg installed.

    pip install -r requirements.txt
    python generate.py --mock --sample --out site

This makes test episodes with beeps instead of speech, using sample words, to check that the pipeline works.
(On Windows use `py` instead of `python`.)

## 1. Accounts and keys
1. **Claude API key:** console.anthropic.com, create an account, add credit, create an API key.
   (The API is billed separately from your Claude subscription.) Default model is `claude-sonnet-5-5`,
   changeable with the `LLM_MODEL` setting.
2. **Azure Speech:** portal.azure.com, create a "Speech" resource (the free F0 tier is enough to start).
   Copy one of its keys and its region (for example `westeurope`). Needs a credit card to sign up.
3. **Your sheet API:** the `/exec` URL and token you already have.

## 2. The GitHub repository
1. Create a new **public** repository, for example `spanish-podcast`
   (free GitHub Pages needs a public repository; see the privacy note below).
2. Upload `generate.py`, `requirements.txt`, `sample_today.json` and `sample_freq.txt` to the top level.
3. Create the workflow file: Add file > Create new file, name it `.github/workflows/nightly.yml`
   (typing the slashes creates the folders) and paste the contents of `nightly.yml`.
4. Settings > Pages > Source: choose **GitHub Actions**.
5. Settings > Secrets and variables > Actions:
   - Secrets: `ANTHROPIC_API_KEY`, `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION`, `SHEET_API_URL`, `SHEET_API_TOKEN`, `FEED_SLUG`
   - Variable: `SITE_BASE_URL` = `https://guym12.github.io/spanish-podcast` (your user and repo name)
   - `FEED_SLUG` is a random word that hides the feed address. Make one with
     `python -c "import secrets; print(secrets.token_urlsafe(12))"`.
6. Actions tab > nightly-lesson > **Run workflow**. The first run takes several minutes.

## 3. Listen
Your feed address is `https://guym12.github.io/spanish-podcast/<FEED_SLUG>/feed.xml`.
On the iPhone, open Apple Podcasts, go to Library, open the top-right menu and choose **Follow a Show by URL**
(the exact place can differ between iOS versions). Paste the address. The four episodes show up, and the show
appears in CarPlay under Podcasts. Pick the length before you drive (a tap, or "Hey Siri, play ... in Podcasts").
Each episode starts and ends with a chime, and blocks are separated by a chime, so you can stop at any block.

## Settings (environment variables)
| Name | Default |
|---|---|
| `LLM_MODEL` | `claude-sonnet-5-5` |
| `HE_VOICE` | `he-IL-AvriNeural` (try `he-IL-HilaNeural`) |
| `ES_VOICE_F` / `ES_VOICE_M` | `es-AR-ElenaNeural` / `es-AR-TomasNeural` |
| `ES_RATE` | `-8%` (slightly slower Spanish; use `0%` later) |
| `TIMEZONE` | `Asia/Jerusalem` |
| `FREQ_URL` | the 50,000-word Spanish list from [FrequencyWords](https://github.com/hermitdave/FrequencyWords) (film subtitles, CC BY-SA 4.0) |
| `SKIP_REFILL` | unset. Set to `1` to skip adding new words for one run |

Listen to a lesson and tell me which voices or speeds to change.

## New words: strategy (no stored word list)
Each run first reads `wordState` (read-only). If fewer than 30 new words are waiting, it builds a batch of 30 from three lanes:

| Lane | What | Stage 1 | 2 | 3 | 4 |
|---|---|---|---|---|---|
| core | next words of the online frequency list ([FrequencyWords](https://github.com/hermitdave/FrequencyWords), film subtitles, CC BY-SA 4.0), in Argentine form | 18 | 16 | 15 | 12 |
| theme | words for this week's theme (16 themes rotate by week: café, colectivo, laburo, asado...) | 6 | 7 | 7 | 8 |
| argentine | voseo chunks, lunfardo, Rioplatense expressions | 6 | 7 | 8 | 10 |

- **Stage** comes from the session number, following the 12-month roadmap: 1-90 present tense + voseo, 91-180 adds the
  simple past and imperatives, 181-270 adds the subjunctive, then fast speech and slang. New verb cards use only the
  stage's tenses.
- **One card per base word**: `tenés`, `tengo` and `tiene` are one card (`l:tener` in tags). A new tense later is a new card (`l:tener.past`).
- **Selection in code**: known words and base words are removed here. Claude sees only the 45 list candidates plus the
  stage and theme, never your word list.
- The lanes are **mixed evenly**, so each lesson's new words include some of each. The week's theme also sets the first
  conversation scene.
- The list position is saved in Script Properties (`FREQ_CURSOR`). It only moves past words Claude actually considered.
- **Preview without writing anything:** `python generate.py --words-preview` (or `--mock --sample --words-preview` with no keys).
- Fix any Hebrew directly in the Vocab tab. `sample_freq.txt` holds the first 120 lines of the list, for test runs.

## Your choices for the next lesson
The app's **שיעור** tab saves a topic, a pace and a focus (`getPreferences`). Each run reads them:
- **Topic** replaces the weekly theme: at least 4 conversation scenes, about half the shadowing, and the 6 theme words.
- **Pace** sets the Spanish voice speed: Slow -20%, Normal -8%, Native 0% (`ES_RATE` overrides it).
- **Focus** moves a quarter of each episode's minutes into conversation, review or new words. Totals and the recap stay.
After publishing, the run calls `markPreferencesUsed`, which clears topic and focus unless "keep" is on.

## Language safety net and the free voice tier
- Spanish words that slip into a Hebrew segment are moved into their own Spanish segment before recording (the log says
  how many), so the Hebrew voice never reads Spanish.
- Azure's free tier allows about 20 requests a minute: requests are spaced (`TTS_MIN_INTERVAL`, default 3.2 s), and
  timeouts and "busy" answers are retried. Clips are cached, and the cache is saved even when a run fails.

## What it writes
`site/<slug>/feed.xml`, `site/<slug>/audio/*.mp3`, and `site/<slug>/manifest.json`
(which words each episode contained; the app's after-drive check-in will use it).

## Limits and honest notes
- **Not yet run with real keys.** The pipeline is tested with fake speech and a fake lesson. The first real run is
  the real test; send me the log from the Actions tab if anything fails.
- **Episode lengths follow the content.** If few words are due (normal in the first days), episodes are shorter than
  their target and the log says so. They get closer to 10/20/40/60 as your word list grows.
- **The generator does not record your answers.** Listening in the car can't tell the system what you got right.
  Next step: an after-drive check-in in the app, which uses `manifest.json` and posts the results.
- **Session number:** the generator never advances it. It stays on the same lesson until you close the session.
- **Privacy:** the repository, the feed and the audio are public on the internet, hidden only by the random address.
  They contain your lesson words, not personal data. Don't share the feed address.
- **Cost (rough, check current prices):** Azure neural speech is about $16 per million characters after the free
  tier (500,000 characters a month); a full lesson is roughly 15,000-25,000 new characters, and repeated clips are
  cached. Claude: a few cents to about 20 cents per night. The GitHub workflow is free for a public repository.
