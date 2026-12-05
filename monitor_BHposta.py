#!/usr/bin/env python3
"""
monitor_BHposta.py - BH Posta international Dopisnica (postcard) monitor.

Flow:
  1. Open the BH Posta calculator
  2. Click the "Međunarodni promet" tab
  3. Select Dopisnica
  4. For every destination in the "odredišna zemlja" drop-down:
       select "I stopa: do 20g" (if present) and click "Izračunaj" (if present)
  5. Write bh_posta_output.txt (no timestamps, so only real changes show up)

Suspended destinations:
  A) "Prijem pošiljaka se trenutno ne vrši..." message shown
  B) neither price/delivery time nor the message shown, even after clicking
     "Izračunaj" a second time
  C) destination missing from the drop-down

Safety: if the page or the drop-down cannot be read, or too many checks fail,
the script exits with an error and does NOT overwrite the output file.
"""

import re
import sys
import time
import unicodedata
from pathlib import Path

from playwright.sync_api import sync_playwright

# ============================================================
# CONFIG
# ============================================================

URL = "https://bhpwebout.posta.ba/KalkulatorCijena_WEB_app/Bos/Default.aspx"
OUTPUT_FILE = "bh_posta_output.txt"

TAB_SELECTOR = "#ASPxTabControl1_AT1T"          # "Međunarodni promet"

# Tried in order after the tab is opened. First visible match is clicked.
DOPISNICA_SELECTORS = [
    'input[alt*="opisnica" i]',
    'input[title*="opisnica" i]',
    'img[alt*="opisnica" i]',
    'a:has-text("Dopisnica")',
    'text=Dopisnica',
    "#ImageButton8",
]

# The Dopisnica form has its own "Izračunaj" button. Tried in order; the
# first VISIBLE match is used. If none is visible, the script relies on the
# page calculating automatically when the destination changes.
CALCULATE_SELECTORS = [
    'input[id*="MeDo"][id*="Izracun" i]',
    'input[type="submit"][value*="Izra" i]',
    'input[type="button"][value*="Izra" i]',
    'button:has-text("Izračunaj")',
]

MIN_DESTINATION_OPTIONS = 100     # a select with this many options = country list
MIN_DESTINATIONS_SANITY = 150     # fewer than this = something is wrong, abort
MAX_ERRORS_ALLOWED = 3
RETRIES_PER_COUNTRY = 2
READ_DESTINATION_ATTEMPTS = 4
RESULT_WAIT_SECONDS = 6           # wait per click for a price or message
MAX_RUNTIME_SECONDS = 28 * 60

SUSPENDED_MESSAGE_NORMALIZED = "PRIJEM POSILJAKA SE TRENUTNO NE VRSI"

# Statuses: AVAILABLE, SUSPENDED_A (message shown), SUSPENDED_B (price and
# message missing after a second click), ERROR (could not be checked).
SUSP = ("SUSPENDED_A", "SUSPENDED_B")

# Destinations that are ignored completely (exact name, ignoring case/accents).
IGNORED_DESTINATIONS = [
    "Azori",
    "Bouvet Island",
    "Canary Islands",
    "Kanarski Otoci",
    "Channel Islands",
    "Heard Island",
    "McDonald Island",
    "McDonald Islands",
    "Heard Island and McDonald Islands",
    "Italijanske poste",
    "Madeira",
    "RIA",
]

# Also ignored when the drop-down name contains any of these phrases.
IGNORED_CONTAINS = [
    "BOUVET",
    "HEARD ISLAND",
    "MCDONALD",
    "CANARY",
    "KANARSKI",
    "CHANNEL ISLANDS",
]

# Bosnia and Herzegovina is the sending country, not a destination.
EXCLUDED_NUMBERS = {29}

# Dropdown names that stand for several Postcrossing destinations.
MULTI_ALIASES = {
    "HOLANDSKI ANTILI": [13, 28, 57, 200],
    "NIZOZEMSKI ANTILI": [13, 28, 57, 200],
    "NETHERLANDS ANTILLES": [13, 28, 57, 200],
}

# If the parent is available and the child has no entry of its own,
# the child is available too.
INHERIT = {
    75: [2],      # Finland   -> Åland Islands
    165: [212],   # Norway    -> Svalbard and Jan Mayen
    149: [245],   # Morocco   -> Western Sahara
}

# Combined destinations: if any listed component is suspended, the whole
# destination is suspended (even if another component is available).
# number: [(label used in the note, [normalized words that identify it]), ...]
GROUP_RULES = {
    10: [("Antigua", ["ANTIGUA", "ANTIGA", "ANTIGVA"]),
         ("Barbuda", ["BARBUDA"])],
    28: [("Bonaire", ["BONAIRE"]),
         ("Eustatius", ["EUSTATIUS"]),
         ("Saba", ["SABA"])],
    185: [("Ascension", ["ASCENSION"]),
          ("Tristan da Cunha", ["TRISTAN"])],
    186: [("Kitts", ["KITTS", "KITS"]),
          ("Nevis", ["NEVIS"])],
    204: [("Somalia", ["SOMALIA", "SOMALIJA"]),
          ("Somaliland", ["SOMALILAND"])],
    224: [("Trinidad", ["TRINIDAD"]),
          ("Tobago", ["TOBAGO"])],
}

# ============================================================
# MASTER LIST:  "number|name used in the output|local name; alias; alias ..."
# The first alias is the local (Bosnian) name used for destinations that are
# missing from the BH Posta drop-down. All names are matched without
# diacritics, case or punctuation.
# ============================================================

MASTER_LINES = [
    "1|Afghanistan|Afganistan",
    "2|Åland Islands|Alandska ostrva; Aland",
    "3|Albania|Albanija",
    "4|Algeria|Alžir",
    "5|American Samoa|Američka Samoa",
    "6|Andorra|Andora",
    "7|Angola|Angola",
    "8|Anguilla|Angvila; Anguila",
    "9|Antarctica|Antarktik; Antarktika",
    "10|Antigua and Barbuda|Antigva i Barbuda; Antiga i Barbuda; Antigua & Barbuda; Antigua; Barbuda",
    "11|Argentina|Argentina",
    "12|Armenia|Armenija",
    "13|Aruba|Aruba",
    "14|Australia|Australija",
    "15|Austria|Austrija",
    "16|Azerbaijan|Azerbejdžan",
    "17|Bahamas|Bahami",
    "18|Bahrain|Bahrein",
    "19|Bangladesh|Bangladeš",
    "20|Barbados|Barbados",
    "21|Belarus|Bjelorusija",
    "22|Belgium|Belgija",
    "23|Belize|Belize",
    "24|Benin|Benin",
    "25|Bermuda|Bermudi",
    "26|Bhutan|Butan",
    "27|Bolivia|Bolivija",
    "28|Bonaire, Sint Eustatius and Saba|Bonaire; Sint Eustatius; Saint Eustatius; Sveti Eustatius; Eustatius; Saba",
    "29|Bosnia-Herzegovina|Bosna i Hercegovina; Bosnia and Herzegovina",
    "30|Botswana|Bocvana",
    "31|Brazil|Brazil",
    "32|British Indian Ocean Territory|Britanska teritorija Indijskog okeana",
    "33|Brunei|Brunej; Brunei Daruselam; Brunei Darussalam",
    "34|Bulgaria|Bugarska",
    "35|Burkina Faso|Burkina Faso",
    "36|Burundi|Burundi",
    "37|Cabo Verde|Zelenortska Ostrva; Cap-Vert (Zeleni-Rt); Cape Verde",
    "38|Cambodia|Kambodža",
    "39|Cameroon|Kamerun",
    "40|Canada|Kanada",
    "41|Cayman Islands|Kajmanska ostrva; Kajmanski otoci",
    "42|Central African Republic|Centralnoafrička Republika",
    "43|Chad|Čad",
    "44|Chile|Čile",
    "45|China|Kina",
    "46|Christmas Island|Božićno ostrvo",
    "47|Cocos Islands|Kokosova ostrva; Cocos (Keeling) Islands",
    "48|Colombia|Kolumbija",
    "49|Comoros|Komori",
    "50|Congo|Kongo; Kongo (Rep.); Congo (Rep.); Brazzaville; Republic of the Congo",
    "51|Congo (Dem. Rep.)|Demokratska Republika Kongo; Kongo (Dem.Rep.); Democratic Republic of the Congo; Zaire; Kinshasa",
    "52|Cook Islands|Cookova ostrva",
    "53|Costa Rica|Kostarika",
    "54|Côte d'Ivoire|Obala Slonovače; Cote dIvoir; Cote dIvoire; Ivory Coast",
    "55|Croatia|Hrvatska",
    "56|Cuba|Kuba",
    "57|Curaçao|Curacao; Kurakao",
    "58|Cyprus|Kipar",
    "59|Czech Republic|Češka; Češka Republika; Czechia",
    "60|Denmark|Danska",
    "61|Djibouti|Džibuti",
    "62|Dominica|Dominika",
    "63|Dominican Republic|Dominikanska Republika",
    "64|Ecuador|Ekvador",
    "65|Egypt|Egipat",
    "66|El Salvador|Salvador",
    "67|Equatorial Guinea|Ekvatorijalna Gvineja",
    "68|Eritrea|Eritreja",
    "69|Estonia|Estonija",
    "70|Eswatini|Svazilend; Esvatini (Svazilend); Swaziland",
    "71|Ethiopia|Etiopija",
    "72|Falkland Islands / Malvinas|Falklandska ostrva; Falkland Islands",
    "73|Faroe Islands|Farska ostrva; Farski otoci",
    "74|Fiji|Fidži",
    "75|Finland|Finska",
    "76|France|Francuska",
    "77|French Guiana|Francuska Gvajana",
    "78|French Polynesia|Francuska Polinezija; Polinezija; Tahiti",
    "79|French Southern Territories|Francuske južne teritorije",
    "80|Gabon|Gabon",
    "81|Gambia|Gambija",
    "82|Georgia|Gruzija",
    "83|Germany|Njemačka",
    "84|Ghana|Gana",
    "85|Gibraltar|Gibraltar",
    "86|Greece|Grčka",
    "87|Greenland|Grenland",
    "88|Grenada|Grenada",
    "89|Guadeloupe|Gvadalupe; Gvadelupe",
    "90|Guam|Guam",
    "91|Guatemala|Gvatemala",
    "92|Guernsey|Guernsey",
    "93|Guinea|Gvineja",
    "94|Guinea-Bissau|Gvineja Bisau; Gvineja Bisao",
    "95|Guyana|Gvajana",
    "96|Haiti|Haiti",
    "97|Honduras|Honduras",
    "98|Hong Kong|Hong Kong; Hong Kong, Kina",
    "99|Hungary|Mađarska",
    "100|Iceland|Island",
    "101|India|Indija",
    "102|Indonesia|Indonezija",
    "103|Iran|Iran",
    "104|Iraq|Irak",
    "105|Ireland|Irska",
    "106|Isle of Man|Otok Man",
    "107|Israel|Izrael",
    "108|Italy|Italija",
    "109|Jamaica|Jamajka",
    "110|Japan|Japan",
    "111|Jersey|Jersey",
    "112|Jordan|Jordan",
    "113|Kazakhstan|Kazahstan",
    "114|Kenya|Kenija",
    "115|Kiribati|Kiribati",
    "116|Korea (North)|Sjeverna Koreja; Koreja (Dem.Rep.); Dem. People's Rep. of Korea; Korea (Dem. People's Rep.)",
    "117|Korea (South)|Južna Koreja; Koreja (Rep.); Korea (Rep.)",
    "118|Kosovo|Kosovo",
    "119|Kuwait|Kuvajt",
    "120|Kyrgyzstan|Kirgistan",
    "121|Laos|Laos",
    "122|Latvia|Latvija",
    "123|Lebanon|Liban",
    "124|Lesotho|Lesoto",
    "125|Liberia|Liberija",
    "126|Libya|Libija",
    "127|Liechtenstein|Lihtenštajn",
    "128|Lithuania|Litvanija",
    "129|Luxembourg|Luksemburg",
    "130|Macao|Makao; Makao, Kina",
    "131|Madagascar|Madagaskar",
    "132|Malawi|Malavi",
    "133|Malaysia|Malezija",
    "134|Maldives|Maldivi",
    "135|Mali|Mali",
    "136|Malta|Malta",
    "137|Marshall Islands|Maršalova ostrva",
    "138|Martinique|Martinik",
    "139|Mauritania|Mauritanija",
    "140|Mauritius|Mauricijus",
    "141|Mayotte|Majot",
    "142|Mexico|Meksiko",
    "143|Micronesia|Mikronezija; Micronesia, Federated States of",
    "144|Moldova|Moldavija",
    "145|Monaco|Monako",
    "146|Mongolia|Mongolija",
    "147|Montenegro|Crna Gora",
    "148|Montserrat|Montserrat",
    "149|Morocco|Maroko",
    "150|Mozambique|Mozambik",
    "151|Myanmar|Mjanmar; Mianmar; Burma",
    "152|Namibia|Namibija",
    "153|Naoero|Nauru",
    "154|Nepal|Nepal",
    "155|Netherlands|Nizozemska; Holandija",
    "156|New Caledonia|Nova Kaledonija",
    "157|New Zealand|Novi Zeland",
    "158|Nicaragua|Nikaragva",
    "159|Niger|Niger",
    "160|Nigeria|Nigerija",
    "161|Niue|Niue",
    "162|Norfolk Island|Norfolk",
    "163|Northern Mariana Islands|Sjeverna Marijanska ostrva; Mariana Islands",
    "164|North Macedonia|Sjeverna Makedonija; Republika Sjeverna Makedonija; Macedonia",
    "165|Norway|Norveška",
    "166|Oman|Oman",
    "167|Pakistan|Pakistan",
    "168|Palau|Palau",
    "169|Palestine|Palestina",
    "170|Panama|Panama",
    "171|Papua New Guinea|Papua Nova Gvineja",
    "172|Paraguay|Paragvaj",
    "173|Peru|Peru",
    "174|Philippines|Filipini",
    "175|Pitcairn|Pitcairn",
    "176|Poland|Poljska",
    "177|Portugal|Portugal",
    "178|Puerto Rico|Portoriko",
    "179|Qatar|Katar",
    "180|Réunion|Reunion",
    "181|Romania|Rumunija",
    "182|Russia|Rusija; Ruska Federacija",
    "183|Rwanda|Ruanda",
    "184|Saint Barthélemy|Sveti Bartolomej; Sveti Barthelemy",
    "185|Saint Helena, Ascension and Tristan da Cunha|Sveta Helena; Saint Helena; Ascension; Tristan da Cunha",
    "186|Saint Kitts and Nevis|Sveti Kits i Nevis; Saint Kitts; Kitts; Nevis",
    "187|Saint Lucia|Sveta Lucija",
    "188|Saint Martin|Sveti Martin; S. Martin",
    "189|Saint Pierre & Miquelon|Sveti Pierre i Miquelon",
    "190|Saint Vincent and the Grenadines|Sveti Vincent i Grenadini; Sveti Vincent i Grenadine",
    "191|Samoa|Samoa; Western Samoa",
    "192|San Marino|San Marino",
    "193|Sao Tome and Principe|Sao Tome i Principe; Sveti Tome i Principe",
    "194|Saudi Arabia|Saudijska Arabija",
    "195|Senegal|Senegal",
    "196|Serbia|Srbija",
    "197|Seychelles|Sejšeli",
    "198|Sierra Leone|Sijera Leone; Siera Leone",
    "199|Singapore|Singapur",
    "200|Sint Maarten|Sint Maarten",
    "201|Slovakia|Slovačka",
    "202|Slovenia|Slovenija",
    "203|Solomon Islands|Solomonska Ostrva; Solomonski otoci",
    "204|Somalia|Somalija; Somaliland",
    "205|South Africa|Južnoafrička Republika; Južna Afrika",
    "206|South Georgia and S. Sandwich Islands|Južna Georgija; Južna Džodžija i Sandwich otoci",
    "207|South Sudan|Južni Sudan",
    "208|Spain|Španija",
    "209|Sri Lanka|Šri Lanka",
    "210|Sudan|Sudan",
    "211|Suriname|Surinam",
    "212|Svalbard and Jan Mayen|Svalbard",
    "213|Sweden|Švedska",
    "214|Switzerland|Švicarska",
    "215|Syria|Sirija",
    "216|Taiwan|Tajvan; Tajvan - Kina",
    "217|Tajikistan|Tadžikistan",
    "218|Tanzania|Tanzanija",
    "219|Thailand|Tajland",
    "220|Timor-Leste|Istočni Timor; Timor; East Timor",
    "221|Togo|Togo",
    "222|Tokelau|Tokelau",
    "223|Tonga|Tonga",
    "224|Trinidad and Tobago|Trinidad i Tobago; Trinidad; Tobago",
    "225|Tunisia|Tunis",
    "226|Türkiye|Turska; Turkey",
    "227|Turkmenistan|Turkmenistan",
    "228|Turks and Caicos Islands|Turks i Caicos",
    "229|Tuvalu|Tuvalu",
    "230|Uganda|Uganda",
    "231|Ukraine|Ukrajina",
    "232|United Arab Emirates|Ujedinjeni Arapski Emirati; Dubai",
    "233|United Kingdom|Ujedinjeno Kraljevstvo; Great Britain; Velika Britanija; England",
    "234|Uruguay|Urugvaj",
    "235|U.S.A.|Sjedinjene Američke Države; SAD Sjedinjene Americke Države; SAD; USA; United States",
    "236|U.S. Minor Outlying Islands|Američka vanjska ostrva; United States Minor Outlying Islands",
    "237|Uzbekistan|Uzbekistan",
    "238|Vanuatu|Vanuatu",
    "239|Vatican|Vatikan; Holy See; Sveta Stolica",
    "240|Venezuela|Venecuela",
    "241|Vietnam|Vijetnam",
    "242|Virgin Islands (British)|Britanska Djevičanska Ostrva; Virgin Islands, British; British Virgin Islands; Virgin Islands (UK)",
    "243|Virgin Islands of the USA|Američka Djevičanska Ostrva; Amer.Djevičanska Ostrva; Virgin Islands, U.S.; Virgin Islands, US; Virgin Islands",
    "244|Wallis & Futuna|Wallis i Futuna; Walis i Futuna",
    "245|Western Sahara|Zapadna Sahara",
    "246|Yemen|Jemen",
    "247|Zambia|Zambija",
    "248|Zimbabwe|Zimbabve",
]

# ============================================================
# HELPERS
# ============================================================


def log(message=""):
    print(message, flush=True)


def normalize(text):
    if not text:
        return ""
    text = text.replace("&", " AND ").replace("'", "").replace("\u2019", "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.upper().replace("Đ", "D").replace("Ł", "L")
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return " ".join(text.split())


def load_master():
    english = {}
    local = {}
    alias_map = {}
    for line in MASTER_LINES:
        parts = line.split("|")
        number = int(parts[0])
        name = parts[1].strip()
        aliases = [a.strip() for a in parts[2].split(";") if a.strip()]
        english[number] = name
        local[number] = aliases[0] if aliases else name

        names = [name] + aliases
        for part in name.split("/"):
            names.append(part.strip())
        for candidate in names:
            key = normalize(candidate)
            if key and key not in alias_map:
                alias_map[key] = [number]
    return english, local, alias_map


ENGLISH, LOCAL, ALIAS_MAP = load_master()
IGNORED_KEYS = {normalize(x) for x in IGNORED_DESTINATIONS}


def lookup_numbers(dropdown_name):
    key = normalize(dropdown_name)
    if key in MULTI_ALIASES:
        return list(MULTI_ALIASES[key])
    return list(ALIAS_MAP.get(key, []))


def is_ignored(name):
    key = normalize(name)
    if key in IGNORED_KEYS:
        return True
    return any(phrase in key for phrase in IGNORED_CONTAINS)


def is_placeholder(value, text):
    if not value or not value.strip():
        return True
    t = text.strip()
    if not t or t.startswith("-") or t.startswith("*"):
        return True
    if normalize(t).startswith("ODABERI"):
        return True
    return False


# ============================================================
# PAGE HELPERS
# ============================================================

FIND_SELECTS_JS = """
() => Array.from(document.querySelectorAll('select')).map(s => ({
    id: s.id,
    name: s.name,
    visible: !!(s.offsetParent),
    n: s.options.length,
    opts: Array.from(s.options).map(o => [o.value, o.text])
}))
"""

# Reads one select's options in a single atomic step (the page re-renders the
# drop-down after postbacks, so reading option-by-option is unreliable).
READ_OPTIONS_JS = """
(css) => {
    const s = document.querySelector(css);
    if (!s) return null;
    return Array.from(s.options).map(o => [o.value, (o.text || '').trim()]);
}
"""

# Finds a visible radio button whose label mentions "I stopa".
FIND_STOPA_RADIO_JS = """
() => {
    for (const r of document.querySelectorAll('input[type=radio]')) {
        if (!r.offsetParent) continue;
        let label = '';
        if (r.labels && r.labels.length) label = r.labels[0].innerText;
        else if (r.parentElement) label = r.parentElement.innerText;
        if (/I\\s*stopa/i.test(label || '')) {
            return {id: r.id, checked: r.checked};
        }
    }
    return null;
}
"""

# Lists visible form controls (logged once, to help diagnose layout problems).
LIST_CONTROLS_JS = """
() => Array.from(document.querySelectorAll('input, button, select')).filter(
    e => e.offsetParent && e.type !== 'hidden'
).map(e => (e.tagName + ' type=' + (e.type || '') + ' id=' + e.id +
            ' value=' + (e.value || '').slice(0, 30))).slice(0, 80)
"""


def wait_idle(page, timeout=10000):
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


def body_text(page):
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""


def dump_debug(page, label="debug"):
    try:
        Path(f"{label}_page.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=f"{label}_screenshot.png", full_page=True)
        log(f"  (saved {label}_page.html and {label}_screenshot.png)")
    except Exception as exc:
        log(f"  (could not save debug files: {exc})")


def log_visible_controls(page):
    try:
        items = page.evaluate(LIST_CONTROLS_JS)
        log("  Visible controls on the Dopisnica form:")
        for item in items:
            log(f"    {item}")
    except Exception as exc:
        log(f"  (could not list controls: {exc})")


def select_css(info):
    if info.get("id"):
        return f'select[id="{info["id"]}"]'
    return f'select[name="{info["name"]}"]'


def find_controls(page):
    try:
        info = page.evaluate(FIND_SELECTS_JS)
    except Exception:
        return None

    dest = None
    for s in info:
        if s["visible"] and s["n"] >= MIN_DESTINATION_OPTIONS:
            if dest is None or s["n"] > dest["n"]:
                dest = s
    if dest is None:
        return None

    weight_css = None
    weight_value = None
    for s in info:
        if not s["visible"] or s is dest:
            continue
        for value, text in s["opts"]:
            if re.match(r"\s*I\s*stopa", text, re.I):
                weight_css = select_css(s)
                weight_value = value
                break
        if weight_css:
            break

    return {
        "dest": select_css(dest),
        "weight": weight_css,
        "weight_value": weight_value,
    }


def wait_for_controls(page, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        ctl = find_controls(page)
        if ctl:
            return ctl
        time.sleep(0.5)
    return None


def click_tab(page):
    try:
        page.locator(TAB_SELECTOR).click(timeout=10000)
    except Exception:
        page.locator("text=Međunarodni promet").first.click(timeout=10000)
    time.sleep(0.5)
    wait_idle(page)


def click_dopisnica(page):
    for selector in DOPISNICA_SELECTORS:
        try:
            loc = page.locator(selector).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=5000)
                time.sleep(1.0)
                wait_idle(page, 15000)
                log(f"  Dopisnica selected using: {selector}")
                return True
        except Exception:
            continue
    log("  WARNING: Dopisnica button not found; continuing with page default.")
    return False


def setup(page):
    page.goto(URL, wait_until="domcontentloaded", timeout=60000)
    wait_idle(page)
    click_tab(page)
    click_dopisnica(page)

    ctl = wait_for_controls(page, 8)
    if not ctl:
        click_tab(page)
        ctl = wait_for_controls(page, 20)
    if not ctl:
        dump_debug(page, "debug_setup")
        raise RuntimeError("Could not find the destination drop-down.")
    return ctl


def read_destinations(page, ctl):
    """
    Read the whole destination list in one atomic page.evaluate call.
    Retries (re-finding the drop-down each time) if the page is still
    re-rendering or the list looks incomplete.
    Returns (destinations, ctl).
    """
    best = []
    for attempt in range(1, READ_DESTINATION_ATTEMPTS + 1):
        wait_idle(page, 8000)
        time.sleep(1.0)

        fresh = find_controls(page)
        if fresh:
            ctl = fresh

        raw = None
        try:
            raw = page.evaluate(READ_OPTIONS_JS, ctl["dest"])
        except Exception as exc:
            log(f"  read attempt {attempt} failed: {exc}")

        result = []
        if raw:
            for value, text in raw:
                if is_placeholder(value, text):
                    continue
                result.append((value, text))

        log(f"  read attempt {attempt}: {len(result)} destinations")

        if len(result) > len(best):
            best = result
        if len(result) >= MIN_DESTINATIONS_SANITY:
            return result, ctl

    return best, ctl


# ============================================================
# WEIGHT STEP AND CALCULATE BUTTON
# ============================================================


def ensure_weight(page, ctl):
    """Select 'I stopa: do 20g' if the form has it (drop-down or radio)."""
    try:
        if ctl["weight"]:
            weight = page.locator(ctl["weight"])
            if weight.input_value() != ctl["weight_value"]:
                weight.select_option(value=ctl["weight_value"])
                time.sleep(0.4)
                wait_idle(page)
            return

        radio = page.evaluate(FIND_STOPA_RADIO_JS)
        if radio and radio.get("id") and not radio.get("checked"):
            page.locator(f'input[id="{radio["id"]}"]').check(timeout=5000)
            time.sleep(0.4)
            wait_idle(page)
    except Exception:
        # The Dopisnica form may have no weight step at all; not fatal.
        pass


def find_calculate_button(page):
    for selector in CALCULATE_SELECTORS:
        try:
            loc = page.locator(selector)
            for i in range(loc.count()):
                item = loc.nth(i)
                if item.is_visible():
                    return item
        except Exception:
            continue
    return None


def click_calculate(page):
    """Click 'Izračunaj' if it is visible. Returns True if it was clicked."""
    button = find_calculate_button(page)
    if button is None:
        return False
    try:
        with page.expect_response(
            lambda r: r.request.method == "POST", timeout=8000
        ):
            button.click(timeout=5000)
    except Exception:
        # A click with no network response is fine; read the page anyway.
        pass
    wait_idle(page)
    time.sleep(0.3)
    return True


# ============================================================
# RESULT PARSING
# ============================================================


def parse_result(text):
    """
    Return (status, price, delivery).
    Status: AVAILABLE, SUSPENDED_A (message shown), PENDING (nothing yet).
    """
    if SUSPENDED_MESSAGE_NORMALIZED in normalize(text):
        return "SUSPENDED_A", None, None

    idx = text.lower().find("ukupna cijena")
    if idx < 0:
        return "PENDING", None, None

    segment = text[idx:]
    price_m = re.search(r"(\d[\d.]*[,.]\d{2})\s*(?:KM|BAM)", segment, re.I)
    time_m = re.search(
        r"(\d+\s*[-\u2013\u2014]\s*\d+|\d+)\s*(?:radn\w*\s+)?dan\w*",
        segment,
        re.I,
    )
    if price_m and time_m:
        price = price_m.group(1) + "KM"
        delivery = re.sub(r"\s*[-\u2013\u2014]\s*", "-", time_m.group(1)).strip()
        return "AVAILABLE", price, delivery
    return "PENDING", None, None


def read_result(page, seconds):
    """Wait up to `seconds` for a price or the message; else PENDING."""
    deadline = time.time() + seconds
    while True:
        status, price, delivery = parse_result(body_text(page))
        if status != "PENDING":
            return status, price, delivery
        if time.time() > deadline:
            return "PENDING", None, None
        time.sleep(0.5)


def check_country(page, ctl, value):
    page.locator(ctl["dest"]).select_option(value=value)
    time.sleep(0.5)
    wait_idle(page)

    ensure_weight(page, ctl)

    clicked = click_calculate(page)
    status, price, delivery = read_result(page, RESULT_WAIT_SECONDS)

    if status == "PENDING":
        # Neither a price nor the message: click "Izračunaj" once more.
        if clicked:
            click_calculate(page)
        status, price, delivery = read_result(page, RESULT_WAIT_SECONDS)

    if status == "PENDING":
        return "SUSPENDED_B", None, None
    return status, price, delivery


# ============================================================
# REPORT
# ============================================================


def join_note(labels):
    if not labels:
        return None
    if len(labels) == 1:
        return f"{labels[0]} is suspended"
    return f"{', '.join(labels[:-1])} and {labels[-1]} are suspended"


def group_status(n, entries):
    """
    Decide the final status of one Postcrossing destination.
    Returns (status, note, entry). Status is AVAILABLE, SUSPENDED_A,
    SUSPENDED_B or ERROR.
    """
    # Zaire is an old name: ignore it when a newer Congo (Dem. Rep.) entry exists.
    if n == 51 and len(entries) > 1:
        others = [e for e in entries if "ZAIRE" not in e["norm"].split()]
        if others:
            entries = others

    rules = GROUP_RULES.get(n)
    if rules:
        trig = []
        for e in entries:
            words = e["norm"].split()
            labels = [
                label
                for label, keywords in rules
                if any(k in words for k in keywords)
            ]
            if labels:
                trig.append((e, labels))

        bad = [(e, lab) for e, lab in trig if e["status"] in SUSP]
        if bad:
            notes = []
            for e, lab in bad:
                # An entry covering several components has no single label.
                if len(lab) == 1 and lab[0] not in notes:
                    notes.append(lab[0])
            return bad[0][0]["status"], join_note(notes), bad[0][0]

        err = [e for e, _ in trig if e["status"] == "ERROR"]
        if err:
            return "ERROR", None, err[0]

    ok = [e for e in entries if e["status"] == "AVAILABLE"]
    if ok:
        return "AVAILABLE", None, ok[0]

    err = [e for e in entries if e["status"] == "ERROR"]
    if err:
        return "ERROR", None, err[0]

    susp = [e for e in entries if e["status"] in SUSP]
    first = susp[0] if susp else entries[0]
    return first["status"], None, first


def build_report(results):
    groups = {}
    first_index = {}
    unmapped = []
    na_entries = []

    for idx, entry in enumerate(results):
        numbers = lookup_numbers(entry["name"])
        if not numbers:
            unmapped.append(entry)
        elif len(numbers) > 1:
            na_entries.append((idx, entry, numbers))
        else:
            n = numbers[0]
            groups.setdefault(n, []).append(entry)
            first_index.setdefault(n, idx)

    # Netherlands Antilles: ignored for any place that is listed separately;
    # every missing place takes the Netherlands Antilles status.
    for idx, entry, numbers in na_entries:
        for n in numbers:
            if n not in groups:
                groups[n] = [entry]
                first_index[n] = idx

    final = {}
    for n, entries in groups.items():
        final[n] = group_status(n, entries)

    rows = []  # (sort key, status, line)
    for n, (status, note, e) in final.items():
        key = first_index[n]
        if status == "AVAILABLE":
            line = f"{n}. {e['name']} ({ENGLISH[n]}) {e['price']} {e['delivery']} days"
        elif status in SUSP and note:
            line = f"{n}. {ENGLISH[n]} ({note})"
        else:
            line = f"{n}. {e['name']} ({ENGLISH[n]})"
        rows.append((key, status, line))

    # Finland -> Åland, Norway -> Svalbard, Morocco -> Western Sahara.
    inherited = set()
    for parent, children in INHERIT.items():
        if parent in final and final[parent][0] == "AVAILABLE":
            pe = final[parent][2]
            for child in children:
                if child in groups:
                    continue  # it has its own entry
                inherited.add(child)
                line = (
                    f"{child}. {LOCAL[child]} ({ENGLISH[child]}) "
                    f"{pe['price']} {pe['delivery']} days "
                    f"(same as {ENGLISH[parent]})"
                )
                rows.append((first_index[parent] + 0.5, "AVAILABLE", line))

    rows.sort(key=lambda r: r[0])
    available = [r[2] for r in rows if r[1] == "AVAILABLE"]
    suspended_a = [r[2] for r in rows if r[1] == "SUSPENDED_A"]
    suspended_b = [r[2] for r in rows if r[1] == "SUSPENDED_B"]
    errors = [r[2] for r in rows if r[1] == "ERROR"]

    missing = [
        f"{n}. {LOCAL[n]} ({ENGLISH[n]})"
        for n in sorted(ENGLISH)
        if n not in groups and n not in inherited and n not in EXCLUDED_NUMBERS
    ]

    unmapped_lines = [f"{e['name']}  [{e['status']}]" for e in unmapped]

    def block(title, lines):
        out = [title, "=" * 80]
        out.extend(lines if lines else ["None"])
        out.extend(["", ""])
        return out

    lines = []
    lines += block(
        "AVAILABLE DESTINATIONS (order of BH Posta drop-down)", available
    )
    lines += block(
        "SUSPENDED DESTINATIONS - A) SHIPMENTS NOT ACCEPTED MESSAGE "
        "(order of BH Posta drop-down)",
        suspended_a,
    )
    lines += block(
        "SUSPENDED DESTINATIONS - B) PRICE AND MESSAGE MISSING "
        "(order of BH Posta drop-down)",
        suspended_b,
    )
    lines += block(
        "SUSPENDED DESTINATIONS - C) MISSING FROM BH POSTA DROP-DOWN "
        "(Postcrossing number order)",
        missing,
    )
    lines += block(
        "UNMAPPED BH POSTA NAMES (add an alias in monitor_BHposta.py)",
        unmapped_lines,
    )
    lines += block("CHECK ERRORS (could not be checked)", errors)
    lines += [
        "SUMMARY",
        "=" * 80,
        f"AVAILABLE: {len(available)}",
        f"SUSPENDED A (shipments not accepted): {len(suspended_a)}",
        f"SUSPENDED B (price and message missing): {len(suspended_b)}",
        f"SUSPENDED C (missing from drop-down): {len(missing)}",
        f"UNMAPPED: {len(unmapped_lines)}",
        f"ERRORS: {len(errors)}",
    ]

    return "\n".join(lines) + "\n", len(available), len(errors)


# ============================================================
# MAIN
# ============================================================


def main():
    start = time.time()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context = browser.new_context(
            locale="bs-BA", viewport={"width": 1366, "height": 900}
        )
        page = context.new_page()
        page.set_default_timeout(30000)

        try:
            log("Opening BH Posta calculator...")
            ctl = setup(page)
            log(f"  Destination drop-down: {ctl['dest']}")
            log(f"  Weight drop-down: {ctl['weight']} (value {ctl['weight_value']})")
            log_visible_controls(page)

            raw, ctl = read_destinations(page, ctl)
            log(f"Drop-down entries found: {len(raw)}")

            destinations = []
            seen = set()
            for value, text in raw:
                key = normalize(text)
                if is_ignored(text):
                    log(f"  ignoring: {text}")
                    continue
                if lookup_numbers(text) == [29]:
                    log(f"  ignoring (sending country): {text}")
                    continue
                if key in seen:
                    log(f"  duplicate skipped: {text}")
                    continue
                seen.add(key)
                destinations.append((value, text))

            if len(destinations) < MIN_DESTINATIONS_SANITY:
                dump_debug(page, "debug_dropdown")
                raise RuntimeError(
                    f"Only {len(destinations)} destinations found; expected "
                    f"at least {MIN_DESTINATIONS_SANITY}."
                )

            log(f"Checking {len(destinations)} destinations...")

            results = []
            error_count = 0
            debug_saved = False

            for i, (value, name) in enumerate(destinations, start=1):
                if time.time() - start > MAX_RUNTIME_SECONDS:
                    raise RuntimeError("Maximum runtime reached; output not written.")

                outcome = None
                for attempt in range(1, RETRIES_PER_COUNTRY + 1):
                    try:
                        outcome = check_country(page, ctl, value)
                        break
                    except Exception as exc:
                        log(f"    attempt {attempt} failed for {name}: {exc}")
                        if not debug_saved:
                            dump_debug(page, "debug_error")
                            debug_saved = True
                        if attempt < RETRIES_PER_COUNTRY:
                            try:
                                ctl = setup(page)
                            except Exception as exc2:
                                log(f"    re-setup failed: {exc2}")

                if outcome is None:
                    status, price, delivery = "ERROR", None, None
                    error_count += 1
                else:
                    status, price, delivery = outcome

                results.append(
                    {
                        "name": name,
                        "norm": normalize(name),
                        "status": status,
                        "price": price,
                        "delivery": delivery,
                    }
                )

                extra = f" {price} {delivery}" if status == "AVAILABLE" else ""
                log(f"[{i}/{len(destinations)}] {name}: {status}{extra}")

                if error_count > MAX_ERRORS_ALLOWED:
                    raise RuntimeError(
                        f"Too many errors ({error_count}); output not written."
                    )

        finally:
            browser.close()

    report, available_count, _ = build_report(results)

    if available_count == 0:
        raise RuntimeError("No available destinations found; output not written.")

    Path(OUTPUT_FILE).write_text(report, encoding="utf-8")
    log(f"\nOutput written to {Path(OUTPUT_FILE).resolve()}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("\nInterrupted.")
        sys.exit(1)
    except Exception as exc:
        log(f"\nFATAL ERROR: {exc}")
        sys.exit(1)

# END OF FILE
