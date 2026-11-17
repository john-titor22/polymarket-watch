"""Where is a market about? Matches countries, capitals, leaders and hotspots in its title -> (place, lat, lon).
The US is chosen only when nothing else matches ("Trump and Putin meet" is about Russia, not the US)."""
import re

# name: (lat, lon, aliases)  -- approximate centroids / capitals, good enough for a globe
PLACES = {
    "United States": (38.9, -77.0, r"\bu\.?s\.?a?\b|united states|america|washington|white house|trump|biden|vance|pentagon|congress|senate|fed\b|new york|california|texas"),
    "Canada": (45.4, -75.7, r"canada|ottawa|carney|trudeau"),
    "Mexico": (19.4, -99.1, r"mexic|sheinbaum"),
    "Greenland": (64.2, -51.7, r"greenland|nuuk"),
    "Cuba": (23.1, -82.4, r"\bcuba|havana"),
    "Venezuela": (10.5, -66.9, r"venezuel|maduro|caracas|machado|delcy|cilia flores|edmundo gonz"),
    "Colombia": (4.7, -74.1, r"colombia|bogot|petro\b"),
    "Brazil": (-15.8, -47.9, r"brazil|bras[ií]lia|lula|bolsonaro"),
    "Argentina": (-34.6, -58.4, r"argentin|milei|buenos aires"),
    "Chile": (-33.4, -70.6, r"\bchile|santiago"),
    "Peru": (-12.0, -77.0, r"\bperu\b|lima\b"),
    "Ecuador": (-0.2, -78.5, r"ecuador|quito|noboa"),
    "Bolivia": (-16.5, -68.1, r"bolivia"),
    "Haiti": (18.6, -72.3, r"haiti"),
    "Panama": (9.0, -79.5, r"panama"),
    "United Kingdom": (51.5, -0.1, r"\bu\.?k\.?\b|united kingdom|britain|british|london|starmer|farage|england|scotland"),
    "France": (48.9, 2.35, r"france|french|paris|macron|le pen|bardella|m[ée]lenchon"),
    "Germany": (52.5, 13.4, r"german|berlin|merz|afd\b|bundestag"),
    "Italy": (41.9, 12.5, r"ital(y|ian)|rome\b|meloni"),
    "Spain": (40.4, -3.7, r"spain|spanish|madrid|s[aá]nchez"),
    "Portugal": (38.7, -9.1, r"portug|lisbon"),
    "Netherlands": (52.4, 4.9, r"netherlands|dutch|amsterdam|wilders"),
    "Belgium": (50.85, 4.35, r"belgi|brussels"),
    "Poland": (52.2, 21.0, r"poland|polish|warsaw|tusk|nawrocki"),
    "Hungary": (47.5, 19.0, r"hungar|budapest|orb[aá]n|magyar"),
    "Romania": (44.4, 26.1, r"romania|bucharest"),
    "Czechia": (50.1, 14.4, r"czech|prague|babi[sš]"),
    "Serbia": (44.8, 20.5, r"serbia|belgrade|vu[cč]i[cć]"),
    "Greece": (37.98, 23.7, r"greece|greek|athens"),
    "Norway": (59.9, 10.75, r"norw|oslo|nobel"),
    "Sweden": (59.3, 18.1, r"swed|stockholm"),
    "Finland": (60.2, 24.9, r"finland|helsinki"),
    "Denmark": (55.7, 12.6, r"denmark|danish|copenhagen|frederiksen"),
    "Ireland": (53.35, -6.3, r"ireland|irish|dublin"),
    "Switzerland": (46.95, 7.45, r"switzerland|swiss|geneva|davos"),
    "Moldova": (47.0, 28.85, r"moldova|chi[sș]in"),
    "Georgia": (41.7, 44.8, r"\bgeorgia(n)?\b(?! ?(state|senate|governor))|tbilisi"),
    "Armenia": (40.2, 44.5, r"armenia|yerevan|pashinyan"),
    "Azerbaijan": (40.4, 49.9, r"azerbaijan|baku|aliyev"),
    "Turkey": (39.9, 32.85, r"turk(ey|iye|ish)|ankara|istanbul|erdo[gğ]an"),
    "Ukraine": (50.45, 30.5, r"ukrain|kyiv|kiev|zelensk|donbas|donetsk|kharkiv|zaporizh|odesa|kherson|lyman|pokrovsk|kursk"),
    "Crimea": (44.95, 34.1, r"crimea|sevastopol"),
    "Russia": (55.75, 37.6, r"russia|moscow|kremlin|putin|lavrov|medvedev"),
    "Belarus": (53.9, 27.55, r"belarus|minsk|lukashenk"),
    "Israel": (31.8, 35.2, r"israel|jerusalem|tel aviv|netanyahu|idf\b|knesset|bennett|gantz"),
    "Gaza": (31.45, 34.4, r"gaza|hamas|rafah|sinwar"),
    "West Bank": (31.9, 35.2, r"west bank|palestin|abbas"),
    "Lebanon": (33.9, 35.5, r"leban|beirut|hezbollah"),
    "Syria": (33.5, 36.3, r"syria|damascus|assad|al-sharaa|jolani"),
    "Iraq": (33.3, 44.4, r"\biraq|baghdad"),
    "Iran": (35.7, 51.4, r"\biran|tehran|khamenei|pezeshkian|irgc|persian"),
    "Strait of Hormuz": (26.6, 56.3, r"hormuz|persian gulf blockade|iranian blockade"),
    "Saudi Arabia": (24.7, 46.7, r"saudi|riyadh|\bmbs\b"),
    "Yemen": (15.35, 44.2, r"yemen|houthi|sanaa|red sea"),
    "Qatar": (25.3, 51.5, r"qatar|doha"),
    "UAE": (24.45, 54.4, r"\buae\b|emirates|dubai|abu dhabi"),
    "Egypt": (30.05, 31.25, r"egypt|cairo|sisi"),
    "Libya": (32.9, 13.2, r"libya|tripoli"),
    "Sudan": (15.5, 32.55, r"\bsudan|khartoum|rsf\b"),
    "Ethiopia": (9.0, 38.75, r"ethiopi|addis"),
    "Somalia": (2.05, 45.3, r"somali|mogadishu"),
    "Nigeria": (9.05, 7.5, r"nigeria|abuja|lagos"),
    "South Africa": (-25.75, 28.2, r"south africa|pretoria|ramaphosa"),
    "DR Congo": (-4.3, 15.3, r"congo|kinshasa|m23\b"),
    "Morocco": (34.0, -6.85, r"morocc|rabat"),
    "Algeria": (36.75, 3.05, r"algeri|algiers"),
    "Afghanistan": (34.55, 69.2, r"afghan|kabul|taliban"),
    "Pakistan": (33.7, 73.05, r"pakistan|islamabad|imran khan|sharif|munir"),
    "India": (28.6, 77.2, r"\bindia|delhi|modi\b"),
    "Bangladesh": (23.8, 90.4, r"bangladesh|dhaka"),
    "China": (39.9, 116.4, r"china|chinese|beijing|xi jinping|\bxi\b|\bccp\b|prc\b"),
    "Taiwan": (25.03, 121.55, r"taiwan|taipei|lai ching|kmt\b"),
    "Hong Kong": (22.3, 114.2, r"hong kong"),
    "North Korea": (39.0, 125.75, r"north korea|pyongyang|kim jong"),
    "South Korea": (37.55, 127.0, r"south korea|seoul|lee jae"),
    "Japan": (35.7, 139.7, r"japan|tokyo|takaichi|ishiba"),
    "Philippines": (14.6, 121.0, r"philippin|manila|marcos|duterte"),
    "Vietnam": (21.0, 105.85, r"vietnam|hanoi"),
    "Thailand": (13.75, 100.5, r"thai(land)?\b|bangkok"),
    "Cambodia": (11.55, 104.9, r"cambodia|phnom penh"),
    "Myanmar": (19.75, 96.1, r"myanmar|burma"),
    "Indonesia": (-6.2, 106.85, r"indonesia|jakarta|prabowo"),
    "Malaysia": (3.15, 101.7, r"malaysia|kuala lumpur"),
    "Australia": (-35.3, 149.1, r"australia|canberra|albanese"),
    "New Zealand": (-41.3, 174.8, r"new zealand"),
    "Kazakhstan": (51.15, 71.45, r"kazakh"),
    "Antarctica": (-75.0, 0.0, r"antarctic"),
}
_RX = {name: re.compile(rx, re.I) for name, (_, _, rx) in PLACES.items()}


def locate(*texts):
    """Best place for a market from its texts (title first). Returns dict or None."""
    text = " ".join(t for t in texts if t)
    hits = []
    for name, rx in _RX.items():
        found = list(rx.finditer(text))
        if found:
            hits.append((name != "United States", len(found), -found[0].start(), name))
    if not hits:
        return None
    hits.sort(reverse=True)
    name = hits[0][3]
    lat, lon, _ = PLACES[name]
    return {"place": name, "lat": lat, "lon": lon}


def theme_regex(place):
    """Keywords that make another market 'on the same theme' as this place."""
    return PLACES[place][2] if place in PLACES else None


if __name__ == "__main__":
    for t in ["Where will Trump and Putin meet next?", "Will China invade Taiwan by end of 2026?", "US announces end of Iranian blockade",
              "Taipei Mayor Election Winner", "Venezuela leader end of 2026?", "Fed decision in December", "Will Ukraine recapture Crimean territory"]:
        print(t, "->", locate(t))
