#!/usr/bin/env python3
"""
Nightly lesson generator: Hebrew -> Argentine Spanish drive lessons.

Flow: refill new words when the queue is low (online frequency list -> Claude adds Argentine form + Hebrew for
      just those words -> sheet) -> sheet API (today's word slice) -> Claude writes the lesson script (JSON) -> Azure TTS voices it
      -> audio is stitched with silent gaps -> 4 episodes (10/20/40/60 min) -> private podcast feed.

Run locally without any keys to test the pipeline:   python generate.py --mock --sample
Real run (keys come from environment variables, see README.md):   python generate.py
"""
import argparse, hashlib, html, json, os, pathlib, re, sys, time
from datetime import datetime, timedelta
from email.utils import format_datetime
from zoneinfo import ZoneInfo

import requests
from pydub import AudioSegment
from pydub.generators import Sine

# ---------------------------------------------------------------- config
# Minutes per block for each episode length (same table as the design doc, section 5A).
VARIANTS = {
    "Mini":     {"minutes": 10, "review": 5,  "new": 3,  "conversation": 0,  "shadowing": 0,  "recap": 2},
    "Short":    {"minutes": 20, "review": 6,  "new": 6,  "conversation": 6,  "shadowing": 0,  "recap": 2},
    "Standard": {"minutes": 40, "review": 8,  "new": 10, "conversation": 15, "shadowing": 5,  "recap": 2},
    "Full":     {"minutes": 60, "review": 10, "new": 15, "conversation": 20, "shadowing": 10, "recap": 5},
}
BLOCK_ORDER = ["review", "new", "conversation", "shadowing", "recap"]
# Learner preferences for the next lesson (set in the app, stored by the sheet API).
PACE_RATE = {"Slow": "-20%", "Normal": "-8%", "Native": "0%"}   # Spanish speaking rate
PREFS_DEFAULT = {"topic": "", "pace": "Normal", "focus": "balanced", "keep": False}
FOCUS_SHARE = 0.25  # "focus" moves this share of an episode's minutes into the chosen block


def adjust_variants(variants, focus):
    """Shift time toward the block the learner asked for. Totals and the recap never change."""
    target = {"conversation": "conversation", "review": "review", "new": "new"}.get(focus)
    if not target:
        return variants
    out = {}
    for name, cfg in variants.items():
        cfg = dict(cfg)
        donors = [b for b in ("review", "new", "conversation", "shadowing") if b != target and cfg[b] > 0]
        move = round(cfg["minutes"] * FOCUS_SHARE)
        pool = sum(cfg[b] for b in donors)
        if donors and pool > 0:
            moved = 0
            for b in donors:
                take = min(cfg[b], round(move * cfg[b] / pool))
                cfg[b] -= take
                moved += take
            cfg[target] += moved
        out[name] = cfg
    return out
HE_NAMES = {"Mini": "קצר מאוד", "Short": "קצר", "Standard": "רגיל", "Full": "מלא"}
RATE = 24000  # audio sample rate (Hz)
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Jerusalem"))


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        sys.exit(f"Missing environment variable: {name}")
    return v


# ---------------------------------------------------------------- 0. new words (no stored curriculum)
# Strategy (design doc 4.5 and 5.3). When fewer than REFILL_BELOW new words wait in Vocab, build a batch of 30 from
# three lanes, mixed by learning stage:
#   core      - the next words of an online frequency list (the backbone: what you hear most);
#   theme     - words for this week's theme (the same theme also drives one conversation scene);
#   argentine - Rioplatense words, voseo chunks and lunfardo that a general list underrates.
# Selection is in code: known words and base words (lemma keys) are removed here. The model sees only the ~45
# frequency candidates and the stage/theme description, never the Vocab list.
REFILL_BELOW, REFILL_BATCH, CANDIDATES, MAX_ROUNDS = 30, 30, 45, 3
FREQ_URL = "https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/es/es_50k.txt"
HEBREW = re.compile(r"[֐-׿]")
LANES = ("core", "theme", "argentine")
SOURCE = {"core": "frequency", "theme": "theme", "argentine": "argentine"}

# Stages follow the 12-month roadmap; about one session per day.
STAGES = [
    {"until": 90, "name": "1: survival and present tense",
     "focus": "present tense with voseo (vos tenés, querés, sos), survival phrases, the most common words",
     "forms": ["present", "imperative"], "mix": {"core": 18, "theme": 6, "argentine": 6}},
    {"until": 180, "name": "2: telling your day",
     "focus": "simple past (comí, fui, hice), ir a + infinitive, voseo imperatives (decime, mirá, vení), intro to lunfardo",
     "forms": ["present", "imperative", "past"], "mix": {"core": 16, "theme": 7, "argentine": 7}},
    {"until": 270, "name": "3: opinions and native speech",
     "focus": "basic subjunctive (que vengas, ojalá), opinions and arguments, connectors, longer listening",
     "forms": ["present", "imperative", "past", "subjunctive"], "mix": {"core": 15, "theme": 7, "argentine": 8}},
    {"until": None, "name": "4: fast speech, slang and humor",
     "focus": "fast colloquial speech, slang, humor, idioms and cultural references from Buenos Aires",
     "forms": ["present", "imperative", "past", "subjunctive"], "mix": {"core": 12, "theme": 8, "argentine": 10}},
]

# Weekly themes (rotate by ISO week). Practical situations for a visitor or new friend in Buenos Aires.
THEMES = [
    ("cafe", "a café or bar: ordering, paying, medialunas, cortado"),
    ("transport", "getting around: colectivo, subte, taxi, tickets, stops, SUBE card"),
    ("shopping", "shopping and money: prices, sizes, paying, plata, efectivo, the kiosco"),
    ("family", "family and friends: relatives, describing people, age, relationships"),
    ("work", "work and study: laburo, jobs, the office, schedules, meetings"),
    ("home", "home and daily routine: rooms, chores, getting up, cooking"),
    ("food", "food and the asado: meat cuts, dishes, the supermarket, mate"),
    ("directions", "the city and directions: cuadras, esquinas, landmarks, neighborhoods"),
    ("plans", "making plans: days, times, inviting, accepting, cancelling"),
    ("feelings", "feelings and opinions: moods, likes, complaints, encouragement"),
    ("football", "fútbol and sport: the match, teams, cheering, the cancha"),
    ("health", "health: the body, feeling sick, the pharmacy, the doctor"),
    ("phone", "phone and tech: WhatsApp, calls, the internet, apps"),
    ("weather", "weather and seasons: heat, cold, rain, what to wear"),
    ("party", "going out: parties, boliches, music, dancing, drinks"),
    ("travel", "travel: hotel, airport, Mar del Plata, Patagonia, booking"),
]

REFILL_SYSTEM = """You prepare vocabulary cards for a Hebrew-speaking adult learning Argentine (Rioplatense) Spanish by audio.
Return ONLY one JSON object, no commentary."""

REFILL_PROMPT = """Build new vocabulary cards in three lanes. The learner is at stage %(stage)s.
Stage focus: %(focus)s. Allowed verb forms for new cards: %(forms)s.

LANE "core": the "candidates" are the next words of a Spanish frequency list (film subtitles), most common first.
Keep the ones worth a card, at most %(n_core)d. Skip personal names, place names, English words, meaningless
interjections, and Spain-only words with no Argentine use. Give each kept word the form an Argentine speaker uses:
tú forms become voseo (tienes -> tenés, eres -> sos), vosotros forms become ustedes forms, Spain words become
Argentine words (aquí -> acá, coche -> auto). Small words (articles, prepositions) become a short common chunk in
which the word keeps its usual meaning (para -> "para mí"). Use "rank" from the candidate.

LANE "theme": %(n_theme)d words or short phrases for this week's theme: %(theme)s. Most useful first, beginner-friendly
for the stage, Argentine forms. No rank.

LANE "argentine": %(n_ar)d typically Rioplatense items the frequency list underrates: voseo chunks, lunfardo,
everyday Argentine expressions, suited to the stage (stage 1: very common ones like che, dale, re-, bondi; later
stages: more slang and idioms). Add a register note in the Hebrew when a word is rude or very casual. No rank.

FOR EVERY CARD return: "lane", "rank" (core only, else null), "spanish" (the card text), "lemma" (base form, e.g.
tener for tenés; the phrase itself for phrases), "pos" (verb|noun|adj|adv|phrase|other), "tense" (for verbs:
present|imperative|past|subjunctive; else null), "hebrew" (short natural gloss, masculine, a short note in
parentheses if needed), "english" (short gloss), "example" (one short Rioplatense sentence, voseo, max 8 words),
"tags" (1-3 short lowercase tags). Only use allowed verb forms. One card per lemma and tense.
DATA: %(data)s
Reply with exactly: {"words":[...]}"""


def norm_word(w):
    return re.sub(r"[¿?¡!.,;:\"']", "", str(w)).strip().lower()


def stage_for(session):
    for st in STAGES:
        if st["until"] is None or int(session or 0) <= st["until"]:
            return st
    return STAGES[-1]


def week_theme(when=None):
    when = when or datetime.now(TZ)
    return THEMES[when.isocalendar()[1] % len(THEMES)]


def load_prefs(sample):
    if sample:
        today = fetch_today(True)
        raw = {"topic": today.get("requested_topic", ""), "pace": today.get("pace", "Normal"), "focus": today.get("focus", "balanced")}
    else:
        raw = api_get("getPreferences")
    prefs = dict(PREFS_DEFAULT)
    prefs.update({k: v for k, v in (raw or {}).items() if k in PREFS_DEFAULT and v is not None})
    if prefs["pace"] not in PACE_RATE:
        prefs["pace"] = "Normal"
    prefs["topic"] = str(prefs["topic"] or "").strip()[:200]
    return prefs


def lesson_theme(prefs, when=None):
    """The learner's requested topic wins; otherwise the theme of the week. Returns (key, description)."""
    return ("request", prefs["topic"]) if prefs.get("topic") else week_theme(when)


def word_key(w):
    """One card per base word: verbs in present tense share the lemma; other tenses are their own card."""
    lemma = re.sub(r"\s+", "_", norm_word(w.get("lemma") or w.get("spanish", "")))
    tense = str(w.get("tense") or "").lower()
    return f"{lemma}.{tense}" if w.get("pos") == "verb" and tense in ("imperative", "past", "subjunctive") else lemma


def api_get(action, **params):
    r = requests.get(env("SHEET_API_URL", required=True),
                     params={"action": action, "token": env("SHEET_API_TOKEN", required=True), **params}, timeout=90)
    j = r.json()
    if not j.get("ok"):
        sys.exit(f"Sheet API error ({action}): {j.get('error')}")
    return j["data"]


def api_post(action, **body):
    # Apps Script: send JSON as text/plain (no CORS preflight); requests follows the redirect to the result.
    r = requests.post(env("SHEET_API_URL", required=True), timeout=90, headers={"Content-Type": "text/plain"},
                      data=json.dumps({"action": action, "token": env("SHEET_API_TOKEN", required=True), **body}, ensure_ascii=False).encode("utf-8"))
    j = r.json()
    if not j.get("ok"):
        sys.exit(f"Sheet API error ({action}): {j.get('error')}")
    return j["data"]


def load_freq(sample):
    """Return [(rank, word), ...] in frequency order. Lines look like 'palabra 12345'."""
    if sample:
        text = (pathlib.Path(__file__).parent / "sample_freq.txt").read_text(encoding="utf-8")
    else:
        r = requests.get(env("FREQ_URL", FREQ_URL), timeout=60)
        r.raise_for_status()
        text = r.text
    out = []
    for line in text.splitlines():
        w = line.split(" ")[0].strip()
        if w:
            out.append((len(out) + 1, w))
    return out


def pick_candidates(freq, cursor, known, n=CANDIDATES):
    """Next n list words after rank `cursor` that are not already known. Pure code, no model."""
    picked = []
    for rank, w in freq:
        if rank <= cursor or norm_word(w) in known or len(w) < 2 or w.isdigit():
            continue
        picked.append((rank, w))
        if len(picked) >= n:
            break
    return picked


def clean_new_words(raw, candidates, known, known_keys, need, forms):
    """Validate the model's cards and select per lane in code. Returns {lane: [card, ...]} within `need` per lane."""
    ranks = {r for r, _ in candidates}
    out, seen, seen_keys = {l: [] for l in LANES}, set(known), set(known_keys)
    for w in raw.get("words", []) if isinstance(raw, dict) else []:
        if not isinstance(w, dict) or w.get("lane") not in LANES:
            continue
        lane = w["lane"]
        sp, he = str(w.get("spanish", "")).strip(), str(w.get("hebrew", "")).strip()
        if len(out[lane]) >= need.get(lane, 0) or not sp or not HEBREW.search(he) or HEBREW.search(sp):
            continue
        rank = None
        if lane == "core":
            try:
                rank = int(w.get("rank"))
            except (TypeError, ValueError):
                continue
            if rank not in ranks:
                continue
        if w.get("pos") == "verb" and str(w.get("tense") or "present").lower() not in forms:
            continue
        key = word_key(w)
        if norm_word(sp) in seen or not key or key in seen_keys:
            continue
        tags = " ".join(str(w.get("tags", "")).replace(",", " ").split()[:3])
        extra = [f"f{rank}"] if rank else []
        out[lane].append({"spanish": sp, "hebrew": he, "english": str(w.get("english", "")).strip(),
                          "example": str(w.get("example", "")).strip(), "source": SOURCE[lane],
                          "tags": " ".join(x for x in [tags, lane, *extra, f"l:{key}"] if x)})
        seen.add(norm_word(sp)); seen_keys.add(key)
    return out


def interleave(lanes):
    """Mix the lanes evenly, so every lesson's new-word block gets some of each (queue order = row order)."""
    tagged = []
    for n, l in enumerate(LANES):
        ws = lanes.get(l, [])
        tagged += [(i / len(ws), n, w) for i, w in enumerate(ws)]
    return [w for _, _, w in sorted(tagged, key=lambda t: (t[0], t[1]))]


def mock_refill(candidates, need):
    words = [{"lane": "core", "rank": r, "spanish": w, "lemma": w, "pos": "other", "tense": None,
              "hebrew": f"מילה {r}", "english": w, "example": f"Mirá: {w}.", "tags": "mock"}
             for r, w in candidates if r % 3]  # skip every third, as the model would skip some
    for lane in ("theme", "argentine"):
        words += [{"lane": lane, "rank": None, "spanish": f"{lane} {i}", "lemma": f"{lane} {i}", "pos": "phrase",
                   "hebrew": f"ביטוי {i}", "english": f"{lane} {i}", "example": f"Che, {lane} {i}.", "tags": "mock"}
                  for i in range(need.get(lane, 0))]
    return {"words": words}


def refill_vocab(mock, sample, dry_run=False, theme=None):
    """Top up the queue with a strategic batch when it is low. Returns the list of cards added (or previewed)."""
    if sample:
        today = fetch_today(True)
        state = {"queue": 0, "free_rows": 900, "freq_cursor": 0, "session": today["session"], "keys": [],
                 "words": [w["spanish"] for k in ("due", "new", "surprise") for w in today.get(k, [])]}
    else:
        state = api_get("wordState")
    if state["queue"] >= REFILL_BELOW and not dry_run:
        print(f"    queue has {state['queue']} new words waiting; no refill needed")
        return []
    want = min(REFILL_BATCH, state.get("free_rows", REFILL_BATCH))
    if want <= 0:
        print("    warning: Vocab has no free rows; cannot add new words")
        return []
    stage, theme = stage_for(state.get("session")), theme or week_theme()
    mix = dict(stage["mix"])
    if want < REFILL_BATCH:  # scale the mix down when the sheet is nearly full
        mix = {l: round(n * want / REFILL_BATCH) for l, n in mix.items()}
    print(f"    stage {stage['name']}; theme: {'requested topic' if theme[0] == 'request' else theme[0]}; mix {mix}")
    known = {norm_word(w) for w in state["words"]}
    keys = {str(k).lower() for k in state.get("keys", [])}
    freq, cursor = load_freq(sample), int(state.get("freq_cursor") or 0)
    chosen = {l: [] for l in LANES}
    for rnd in range(MAX_ROUNDS):
        need = {l: mix[l] - len(chosen[l]) for l in LANES}
        if rnd > 0:  # later rounds only top up the core lane, then fill any gap with more core words
            need = {"core": want - sum(len(v) for v in chosen.values()), "theme": 0, "argentine": 0}
        if sum(need.values()) <= 0:
            break
        cands = pick_candidates(freq, cursor, known) if need["core"] > 0 else []
        if need["core"] > 0 and not cands:
            print("    warning: reached the end of the frequency list")
        ask = {"core": need["core"], "theme": need["theme"] * 2, "argentine": need["argentine"] * 2}  # extra: code drops known ones
        user = REFILL_PROMPT % {"stage": stage["name"], "focus": stage["focus"], "forms": ", ".join(stage["forms"]),
                                "n_core": ask["core"], "n_theme": ask["theme"], "n_ar": ask["argentine"], "theme": theme[1],
                                "data": json.dumps({"candidates": [{"rank": r, "word": w} for r, w in cands]}, ensure_ascii=False)}
        try:
            raw = mock_refill(cands, ask) if mock else parse_json(call_claude(user, system=REFILL_SYSTEM, max_tokens=12000))
        except Exception as e:
            print(f"    warning: new-word request failed ({e}); lesson continues with the current words")
            break
        got = clean_new_words(raw, cands, known, keys, need, stage["forms"])
        for l in LANES:
            chosen[l] += got[l]
            known |= {norm_word(w["spanish"]) for w in got[l]}
            keys |= {t[2:] for w in got[l] for t in w["tags"].split() if t.startswith("l:")}
        if cands:
            # If the core lane filled up, the model stopped early: only move past the last word it used, so common
            # words it never got to are offered again next time. Otherwise every candidate was considered.
            used = [int(t[1:]) for w in got["core"] for t in w["tags"].split() if re.fullmatch(r"f\d+", t)]
            cursor = max(used) if used and len(got["core"]) >= need["core"] else cands[-1][0]
        print(f"    round {rnd + 1}: " + ", ".join(f"{l} {len(got[l])}" for l in LANES) + (f" (list ranks {cands[0][0]}-{cursor})" if cands else ""))
        if not cands and rnd > 0:
            break
    batch = interleave(chosen)[:want]
    if dry_run:
        print(f"    preview only, nothing written ({len(batch)} cards):")
        for w in batch:
            print(f"      {w['source']:<9} | {w['spanish']} | {w['hebrew']} | {w['example']} | {w['tags']}")
        return batch
    if sample:
        res = {"added": len(batch)}
    else:
        res = api_post("addWords", words=batch, freq_cursor=cursor)
    print(f"    {res['added']} new words added (queue was {state['queue']})")
    return batch


# ---------------------------------------------------------------- 1. today's words
def fetch_today(sample):
    if sample:
        return json.loads((pathlib.Path(__file__).parent / "sample_today.json").read_text(encoding="utf-8"))
    r = requests.get(env("SHEET_API_URL", required=True),
                     params={"action": "today", "lesson": "Full", "token": env("SHEET_API_TOKEN", required=True)},
                     timeout=90)
    j = r.json()
    if not j.get("ok"):
        sys.exit(f"Sheet API error: {j.get('error')}")
    return j["data"]


# ---------------------------------------------------------------- 2. lesson script (LLM)
SYSTEM = """You write spoken audio lessons for a Hebrew-speaking adult learning Argentine (Rioplatense) Spanish.
The learner listens while driving: audio only, no screen. Return ONLY one JSON object, no commentary.

SEGMENT FORMAT
Every lesson item is {"word_id": <id or null>, "segments": [ {"v":"he"|"es"|"en", "t":"text", "p":seconds, "spk":"f"|"m"} ]}.
- v is the language and therefore the voice. NEVER mix languages inside one segment: every Spanish word or
  sentence is its own "es" segment, Hebrew explanations are "he" segments. Use "en" very rarely (a grammar term or cognate).
- A "he" segment must contain NO Latin letters at all, not even one Spanish word, letter or stress mark like "BON-di".
  To talk about a Spanish word, end the Hebrew segment (p=0), give the word as its own "es" segment, then continue in a
  new "he" segment. Do not attach Hebrew prefix letters (ה-, ל-, ב-, ש-, ו-) to a Spanish word: say "המילה" first.
  Wrong: {"v":"he","t":"שים לב ל-tenés, זו צורת vos"}
  Right: {"v":"he","t":"שים לב למילה","p":0}, {"v":"es","t":"tenés","p":0}, {"v":"he","t":"זו הצורה של ווֹס.","p":0}
- p is the silence in seconds AFTER the segment, for the learner to answer or repeat. Use 0 if nothing is expected.
  Typical: 4-6 after a prompt to answer, 3-4 after a Spanish phrase to repeat, 25 for the closing summary.
- "spk" is optional, only for "es" lines in dialogues ("f" or "m") so two different voices can talk.
- Never say the answer before the pause that follows the question.
- Hebrew segments are short (one or two sentences), plain speech, no markdown, no lists, no symbols.

DIALECT AND TEACHING RULES
- Spanish is Rioplatense Argentine: voseo (vos tenés, querés, sos, decime, mirá, vení), simple past instead of
  present perfect, lunfardo only where given or clearly suitable for a beginner. Never use tú forms.
  Do not respell words to show the "sh" sound; the voice handles it. Use the given Argentine word forms exactly.
- The instruction language is Hebrew. The learner is a beginner, so keep Spanish short, slow and clear.
- Flag Hebrew-speaker traps briefly when relevant: the tapped r (not the uvular r), stress usually on the
  second-to-last syllable (not the last), ser vs estar, tener vs "yesh li", the subjunctive.
- Words with box 1 or many misses need extra care: use a new example sentence or a short Hebrew memory hook
  instead of repeating the same drill.
- Be calm and encouraging, never childish.

EXAMPLE of one review item:
{"word_id": 2, "segments": [
  {"v":"he","t":"איך אומרים אוטובוס עירוני, בסלנג ארגנטינאי?","p":5},
  {"v":"es","t":"El bondi.","p":1.5}]}"""

PART1 = """TASK: write two blocks.
1) "review": one item per DUE word, in the same order, using its word_id. Pattern: a short Hebrew cue (the meaning),
   pause p=5, then the Spanish answer (the word, or a short natural sentence with it), p=1.5. Vary the cue style:
   sometimes give a Spanish sentence with the word missing. About 20-25 seconds per word.
2) "new": one item per NEW word, same order, with its word_id. Pattern: the Spanish word (p=1), its Hebrew meaning,
   the Spanish word again for the learner to repeat (p=3), a short Spanish example sentence (p=4), its Hebrew
   translation, then a quick recall check: a Hebrew cue (p=5) and the Spanish answer. About 2 minutes per word.
If there are no due or no new words, return an empty list for that block.
DATA: %s
Reply with exactly: {"review":[...],"new":[...]}"""

PART2 = """TASK: write three blocks for the same session.
1) "conversation": 9 short role-play scenes (a café in Palermo, a taxi, introductions, a bakery, asking directions,
   shopping, a phone call...), each about 2-3 minutes. The learner plays one role. Per scene: a Hebrew setup
   sentence, then alternating lines. The other person's Spanish lines are "es" segments with spk "f" or "m".
   For the learner's turns: a Hebrew cue saying what to say, pause p=6, then the model Spanish reply (p=1).
   Use today's words where natural. Beginner Spanish, voseo.
2) "shadowing": 40 short Spanish sentences (4-8 words) using today's words and voseo. Each item has TWO "es"
   segments with the same sentence: first with p=4, then again with p=3, so the learner repeats it twice with
   the same rhythm and intonation.
3) "recap": exactly one item: a Hebrew instruction to summarise the day aloud in three Spanish sentences (p=25),
   then 3 model Spanish sentences (p=1 each), then a short encouraging Hebrew closing sentence.
The first scene is set in the "lesson_theme" situation. If "theme_requested" is true, the learner asked for this topic:
set at least 4 of the scenes and about half of the shadowing sentences in it.
If recent errors are given, practise them in one scene and in some shadowing sentences.
DATA: %s
Reply with exactly: {"conversation":[...],"shadowing":[...],"recap":[...]}"""


def slim(words):
    return [{k: w.get(k) for k in ("id", "spanish", "hebrew", "example", "box", "tags")} for w in words]


def data_blob(today, theme=None):
    theme = theme or week_theme()
    return json.dumps({"session": today["session"],
                       "due": slim(today.get("due", [])),
                       "new": slim(today.get("new", [])),
                       "surprise_review": slim(today.get("surprise", [])),
                       "recent_errors": today.get("errors", []),
                       "lesson_theme": theme[1],
                       "theme_requested": theme[0] == "request"}, ensure_ascii=False)


def parse_json(text):
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M).strip()
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < 0:
        raise ValueError("no JSON object found")
    return json.loads(t[a:b + 1])


def clean_items(raw, key, allow_empty=False):
    items = raw.get(key)
    if not isinstance(items, list):
        raise ValueError(f"'{key}' is missing or not a list")
    out = []
    for it in items:
        segs = []
        for s in it.get("segments", []):
            v, t = s.get("v"), str(s.get("t", "")).strip()
            if v not in ("he", "es", "en") or not t:
                continue
            try:
                p = max(0.0, min(60.0, float(s.get("p", 0))))
            except (TypeError, ValueError):
                p = 0.0
            segs.append({"v": v, "t": t, "p": p, "spk": s.get("spk") if s.get("spk") in ("f", "m") else None})
        if segs:
            out.append({"word_id": it.get("word_id"), "segments": segs})
    if not out and not allow_empty:
        raise ValueError(f"'{key}' has no usable items")
    return out


LATIN_RUN = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ¿¡][A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’\-]*(?:[\s,]+[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’\-]*)*[?!.]?")


def split_mixed(items):
    """Safety net for the "never mix languages" rule: move Spanish words out of Hebrew segments into their own
    "es" segments, so the Hebrew voice never reads Spanish. Returns how many segments were split."""
    fixed = 0
    for it in items:
        out = []
        for s in it["segments"]:
            runs = [m for m in LATIN_RUN.finditer(s["t"]) if sum(c.isalpha() for c in m.group()) >= 2] if s["v"] == "he" else []
            if not runs:
                out.append(s)
                continue
            fixed += 1
            parts, pos = [], 0
            for m in runs:
                he = s["t"][pos:m.start()].rstrip(" -־").lstrip(" ,;:-־")
                if he.strip(" ,.:;-־\"'"):
                    parts.append({"v": "he", "t": he.strip(), "p": 0, "spk": None})
                parts.append({"v": "es", "t": m.group().strip(" -"), "p": 0, "spk": None})
                pos = m.end()
            tail = s["t"][pos:].lstrip(" ,;:-־")
            if tail.strip(" ,.:;-־\"'"):
                parts.append({"v": "he", "t": tail.strip(), "p": 0, "spk": None})
            parts[-1]["p"] = s["p"]  # the learner's pause stays after the whole sentence
            out += parts
        it["segments"] = out
    return fixed


def lint(items, block):
    for it in items:
        for s in it["segments"]:
            if s["v"] == "he" and re.search(r"[A-Za-zñáéíóúÑ¿¡]{3,}", s["t"]):
                print(f"  warning [{block}]: Spanish/Latin text inside a Hebrew segment: {s['t'][:50]!r}")
            if s["v"] == "es" and re.search(r"[\u0590-\u05FF]", s["t"]):
                print(f"  warning [{block}]: Hebrew inside a Spanish segment: {s['t'][:50]!r}")


def call_claude(user, system=None, max_tokens=16000):
    import anthropic
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
    with client.messages.stream(model=env("LLM_MODEL", "claude-sonnet-5-5"), max_tokens=max_tokens,
                                system=system or SYSTEM, messages=[{"role": "user", "content": user}]) as s:
        msg = s.get_final_message()
    if msg.stop_reason == "max_tokens":
        raise ValueError("model output was cut off")
    return "".join(b.text for b in msg.content if b.type == "text")


def write_part(prompt, today, keys, mock_fn, mock, optional=(), theme=None):
    err = None
    for _ in range(2):
        user = prompt % data_blob(today, theme) + (f"\n\nYour previous reply was rejected ({err}). Return only valid JSON in the required format." if err else "")
        try:
            raw = parse_json(json.dumps(mock_fn(today), ensure_ascii=False) if mock else call_claude(user))
            return {k: clean_items(raw, k, allow_empty=(k in optional)) for k in keys}
        except Exception as e:  # retry once with the reason
            err = str(e)
            print(f"  lesson part rejected: {err}")
    sys.exit("Could not get a valid lesson script from the model.")


# ---- mock lesson (for testing the audio pipeline without keys)
def mock_part1(today):
    review = [{"word_id": w["id"], "segments": [
        {"v": "he", "t": f"איך אומרים בספרדית ארגנטינאית: {w['hebrew'].split(' / ')[0]}?", "p": 5},
        {"v": "es", "t": w["example"], "p": 1.5}]} for w in today.get("due", [])]
    new = [{"word_id": w["id"], "segments": [
        {"v": "es", "t": w["spanish"], "p": 1}, {"v": "he", "t": f"זה אומר {w['hebrew'].split(' / ')[0]}.", "p": 0},
        {"v": "es", "t": w["spanish"], "p": 3}, {"v": "es", "t": w["example"], "p": 4},
        {"v": "he", "t": "איך אומרים את זה שוב?", "p": 5}, {"v": "es", "t": w["spanish"], "p": 1.5}]} for w in today.get("new", [])]
    return {"review": review * 2, "new": new}  # doubled so trimming is visible


def mock_part2(today):
    scene = lambda n: {"word_id": None, "segments": [
        {"v": "he", "t": f"תרחיש {n}: אתה נכנס לבית קפה.", "p": 0},
        {"v": "es", "t": "Buen día, ¿qué te sirvo?", "p": 0, "spk": "f"},
        {"v": "he", "t": "עכשיו אתה מבקש קפה.", "p": 6}, {"v": "es", "t": "Un café, por favor.", "p": 1},
        {"v": "es", "t": "¿Algo más?", "p": 0, "spk": "m"}, {"v": "he", "t": "תבקש מדיאלונה.", "p": 6},
        {"v": "es", "t": "Una medialuna, dale.", "p": 1}] * 3}
    return {"conversation": [scene(n) for n in range(1, 8)],
            "shadowing": [{"word_id": None, "segments": [{"v": "es", "t": "Vos tenés mucho laburo hoy.", "p": 4},
                                                         {"v": "es", "t": "Vos tenés mucho laburo hoy.", "p": 3}]}] * 40,
            "recap": [{"word_id": None, "segments": [{"v": "he", "t": "סכם בעל פה את היום.", "p": 25},
                                                      {"v": "es", "t": "Hoy aprendí palabras nuevas.", "p": 1}]}]}


# ---------------------------------------------------------------- 3. text to speech
class TTS:
    def __init__(self, mock, cache_dir, pace="Normal"):
        self.mock = mock
        self.min_interval = float(env("TTS_MIN_INTERVAL", "3.2"))  # Azure free tier (F0): about 20 requests a minute
        self.last = 0.0
        self.cache = pathlib.Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.voices = {"he": env("HE_VOICE", "he-IL-AvriNeural"), "en": env("EN_VOICE", "en-US-JennyNeural"),
                       "es_f": env("ES_VOICE_F", "es-AR-ElenaNeural"), "es_m": env("ES_VOICE_M", "es-AR-TomasNeural")}
        self.rates = {"he": env("HE_RATE", "0%"), "en": "0%", "es": env("ES_RATE") or PACE_RATE.get(pace, "-8%")}
        self.lang = {"he": "he-IL", "es": "es-AR", "en": "en-US"}
        self.chars = 0

    def voice(self, seg):
        return self.voices["es_m" if seg["spk"] == "m" else "es_f"] if seg["v"] == "es" else self.voices[seg["v"]]

    def ssml(self, seg):
        return (f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{self.lang[seg["v"]]}">'
                f'<voice name="{self.voice(seg)}"><prosody rate="{self.rates[seg["v"]]}">{html.escape(seg["t"])}</prosody></voice></speak>')

    def synth(self, seg):
        if self.mock:
            tone = {"he": 220, "es": 330, "en": 440}[seg["v"]]
            return Sine(tone, sample_rate=RATE).to_audio_segment(duration=max(600, int(len(seg["t"]) * 60)), volume=-35)
        key = hashlib.sha1(f'{self.voice(seg)}|{self.rates[seg["v"]]}|{seg["t"]}'.encode()).hexdigest()
        path = self.cache / f"{key}.mp3"
        if not path.exists():
            region = env("AZURE_SPEECH_REGION", required=True)
            headers = {"Ocp-Apim-Subscription-Key": env("AZURE_SPEECH_KEY", required=True),
                       "Content-Type": "application/ssml+xml",
                       "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3", "User-Agent": "spanish-drive-lessons"}
            url = f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"
            for attempt in range(7):
                wait = self.min_interval - (time.monotonic() - self.last)
                if wait > 0:
                    time.sleep(wait)
                self.last = time.monotonic()
                try:
                    r = requests.post(url, headers=headers, data=self.ssml(seg).encode("utf-8"), timeout=(10, 45))
                except (requests.Timeout, requests.ConnectionError) as e:
                    print(f"    voice request timed out or dropped ({type(e).__name__}); retry {attempt + 1}")
                    time.sleep(min(60, 5 * 2 ** attempt))
                    continue
                if r.status_code == 200 and r.content:
                    path.write_bytes(r.content)
                    self.chars += len(seg["t"])
                    break
                if r.status_code in (429, 500, 502, 503, 504):
                    ra = r.headers.get("Retry-After", "")
                    delay = float(ra) if ra.replace(".", "", 1).isdigit() else min(60, 5 * 2 ** attempt)
                    print(f"    voice service busy ({r.status_code}); waiting {delay:.0f}s")
                    time.sleep(delay)
                    continue
                sys.exit(f"Azure TTS error {r.status_code}: {r.text[:200]}")
            else:
                sys.exit("Azure TTS kept failing; try again later. Clips made so far are cached for the next run.")
        return AudioSegment.from_file(path, format="mp3")


def silence(sec):
    return AudioSegment.silent(duration=int(sec * 1000), frame_rate=RATE)


def render_item(item, tts):
    out = silence(0.3)
    for s in item["segments"]:
        out += tts.synth(s).set_frame_rate(RATE).set_channels(1)
        out += silence(s["p"] if s["p"] > 0 else 0.4)
    return out + silence(0.8)


def chime():
    a = Sine(660, sample_rate=RATE).to_audio_segment(duration=200, volume=-20).fade_out(80)
    b = Sine(880, sample_rate=RATE).to_audio_segment(duration=300, volume=-20).fade_out(150)
    return a + b + silence(0.7)


# ---------------------------------------------------------------- 4. episodes
def build_variant(cfg, rendered):
    audio, used = AudioSegment.empty().set_frame_rate(RATE), {"review": [], "new": []}
    for block in BLOCK_ORDER:
        budget = cfg[block] * 60_000
        if budget <= 0 or not rendered.get(block):
            continue
        audio += chime()
        total, taken = 0, 0
        for item, seg in rendered[block]:
            if taken > 0 and total + len(seg) > budget * 1.1:
                break
            audio += seg
            total += len(seg)
            taken += 1
            if block in used and item.get("word_id") is not None:
                used[block].append(item["word_id"])
    return audio + chime(), used


def write_feed(base_dir, slug, base_url, episodes):
    now = datetime.now(TZ)
    items = ""
    for e in episodes:
        items += (f"<item><title>{html.escape(e['title'])}</title><description>{html.escape(e['desc'])}</description>"
                  f"<guid isPermaLink=\"false\">{e['guid']}</guid><pubDate>{format_datetime(e['pub'])}</pubDate>"
                  f"<enclosure url=\"{base_url}/{slug}/audio/{e['file']}\" length=\"{e['bytes']}\" type=\"audio/mpeg\"/>"
                  f"<itunes:duration>{e['secs']}</itunes:duration><itunes:explicit>false</itunes:explicit></item>\n")
    feed = ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">\n<channel>\n'
            '<title>ספרדית ארגנטינאית: שיעורי נסיעה</title>\n<link>' + f"{base_url}/{slug}/" + '</link>\n<language>he</language>\n'
            '<description>שיעורי ספרדית ארגנטינאית אישיים לנסיעה, מוכנים כל לילה.</description>\n'
            '<itunes:author>Drive lessons</itunes:author>\n<itunes:explicit>false</itunes:explicit>\n<itunes:type>episodic</itunes:type>\n'
            f'<lastBuildDate>{format_datetime(now)}</lastBuildDate>\n{items}</channel>\n</rss>\n')
    (base_dir / "feed.xml").write_text(feed, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="fake LLM and TTS (no keys needed)")
    ap.add_argument("--sample", action="store_true", help="use sample_today.json instead of the sheet API")
    ap.add_argument("--out", default="site")
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--words-preview", action="store_true", help="show the next batch of new words without writing them, then stop")
    args = ap.parse_args()
    prefs = load_prefs(args.sample)
    theme = lesson_theme(prefs)

    if args.words_preview:
        print("Previewing the next batch of new words (nothing is written to the sheet)")
        refill_vocab(args.mock, args.sample, dry_run=True, theme=theme)
        return

    slug = env("FEED_SLUG", "test" if args.mock else None, required=True)
    base_url = env("SITE_BASE_URL", "http://localhost:8000" if args.mock else None, required=True).rstrip("/")
    names = [v.strip() for v in args.variants.split(",") if v.strip() in VARIANTS]
    variants = adjust_variants(VARIANTS, prefs["focus"])
    print(f"Preferences: topic {prefs['topic'] or '(theme of the week: ' + theme[0] + ')'}; pace {prefs['pace']}; focus {prefs['focus']}")

    print("0/5 checking for new words")
    if env("SKIP_REFILL"):
        print("    skipped (SKIP_REFILL is set)")
    else:
        refill_vocab(args.mock, args.sample, theme=theme)

    print("1/5 reading today's words")
    today = fetch_today(args.sample)
    print(f"    session {today['session']}: {len(today.get('due', []))} due, {len(today.get('new', []))} new")

    print("2/5 writing the lesson script")
    blocks = {}
    blocks.update(write_part(PART1, today, ["review", "new"], mock_part1, args.mock, optional=("review", "new"), theme=theme))
    blocks.update(write_part(PART2, today, ["conversation", "shadowing", "recap"], mock_part2, args.mock, theme=theme))
    split = sum(split_mixed(v) for v in blocks.values())
    if split:
        print(f"    moved Spanish words out of {split} Hebrew segments into their own Spanish segments")
    for k, v in blocks.items():
        lint(v, k)

    print("3/5 recording audio (cached clips are reused)")
    tts = TTS(args.mock, env("TTS_CACHE", "tts_cache"), prefs["pace"])
    rendered = {k: [(it, render_item(it, tts)) for it in items] for k, items in blocks.items()}
    for k, v in rendered.items():
        print(f"    {k}: {len(v)} items, {sum(len(s) for _, s in v) / 60000:.1f} min available")

    print("4/5 building episodes")
    out = pathlib.Path(args.out) / slug
    (out / "audio").mkdir(parents=True, exist_ok=True)
    for old in (out / "audio").glob("*.mp3"):
        old.unlink()
    date = datetime.now(TZ).strftime("%Y-%m-%d")
    words = {w["id"]: {"id": w["id"], "spanish": w["spanish"], "hebrew": w["hebrew"]}
             for w in today.get("due", []) + today.get("new", [])}
    episodes, manifest = [], {"date": date, "session": today["session"], "variants": {},
                              "topic": theme[1], "topic_requested": theme[0] == "request",
                              "pace": prefs["pace"], "focus": prefs["focus"]}
    for n, name in enumerate(names):
        audio, used = build_variant(variants[name], rendered)
        fname = f"{date}-s{today['session']}-{name.lower()}.mp3"
        audio.set_channels(1).export(out / "audio" / fname, format="mp3", bitrate="48k")
        secs = round(len(audio) / 1000)
        listed = ", ".join(words[i]["spanish"] for i in used["review"] + used["new"] if i in words)
        episodes.append({"title": f"שיעור {today['session']} · {HE_NAMES[name]} ({VARIANTS[name]['minutes']} דק׳) · {date}",
                         "desc": f"מילים בשיעור: {listed}", "guid": f"{date}-s{today['session']}-{name}", "file": fname,
                         "bytes": (out / "audio" / fname).stat().st_size, "secs": secs,
                         "pub": datetime.now(TZ) - timedelta(minutes=len(names) - 1 - n)})  # longest = newest = top of the list
        manifest["variants"][name] = {"minutes_target": VARIANTS[name]["minutes"], "minutes_actual": round(secs / 60, 1),
                                      "review_ids": used["review"], "new_ids": used["new"]}
        print(f"    {name}: {secs / 60:.1f} min (target {VARIANTS[name]['minutes']}), {len(used['review'])} review + {len(used['new'])} new words")
        if secs / 60 < 0.75 * VARIANTS[name]["minutes"]:
            print(f"    note: {name} is shorter than its target. There were too few words due or the script was short; this is normal early on.")
    manifest["words"] = list(words.values())

    print("5/5 writing feed and manifest")
    write_feed(out, slug, base_url, list(reversed(episodes)))
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    if not args.mock:
        print(f"    new TTS characters this run: {tts.chars}")
    if prefs["topic"] and not args.sample:
        if args.mock:
            print("    (mock) would mark the requested topic as used")
        else:
            r = api_post("markPreferencesUsed", topic=prefs["topic"])
            print("    requested topic used; " + ("cleared for next time" if r.get("cleared") else "kept (keep is on, or a new topic was set)"))
    print(f"Done. Feed: {base_url}/{slug}/feed.xml")


if __name__ == "__main__":
    main()
