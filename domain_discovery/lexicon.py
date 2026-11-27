"""Normalize English terms and retain source-level evidence in columnar batches."""

from concurrent.futures import ThreadPoolExecutor
import csv
import io
import math
from pathlib import Path
import re
import tarfile
import time
import unicodedata
from uuid import uuid4
import zipfile

import cmudict
from lxml import etree
import orjson
import pyarrow as pa
import pyarrow.parquet as pq
from wordfreq import get_frequency_dict

from .inputs import file_hash, open_binary, read_json, receipt_path, single_zip_member, write_json


SPECIAL = str.maketrans({"æ": "ae", "œ": "oe", "ð": "d", "þ": "th", "ø": "o", "ł": "l", "đ": "d",
                        "–": "-", "—": "-", "‑": "-", "‐": "-", "−": "-"})
NON_LABEL = re.compile(r"[^a-z0-9-]+")
LETTER = re.compile(r"[a-z].*[a-z]")
BAD_SCRIPT = re.compile(r"[^\x00-\x7f]+")
SPACE = re.compile(r"\s+")
ROMAN_ONLY = re.compile(r"[MDCLXVI]+")
CORPUS_TOKEN = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*\Z", re.UNICODE)
NEGATIVE_TAGS = {"offensive", "vulgar", "derogatory", "pejorative", "slur", "offensive slang", "obscene"}
WORDNET_POS = {"n": "noun", "v": "verb", "a": "adjective", "s": "adjective", "r": "adverb"}
SCHEMA = pa.schema([
    ("base_word", pa.string()), ("original_word", pa.string()), ("source", pa.string()), ("trust", pa.int8()),
    ("definition", pa.string()), ("category", pa.string()), ("topics", pa.string()), ("flags", pa.string()),
    ("lexical_single", pa.bool_()), ("zipf_frequency", pa.float32()), ("familiarity", pa.float32()),
    ("corpus_count", pa.int64()), ("pronunciation", pa.bool_()),
])
LEXICON_VERSION = 3


def normalize(term):
    """Fold accents and case without inventing labels from non-Latin writing."""
    folded = term.casefold()
    if not folded.isascii():
        folded = unicodedata.normalize("NFKD", folded.translate(SPECIAL))
        for run in BAD_SCRIPT.findall(folded):
            if any(letter.isalpha() for letter in run):
                return None
    label = NON_LABEL.sub("", folded).strip("-")
    return label if LETTER.search(label) else None


def clean(text):
    return SPACE.sub(" ", text.strip()) if text and text.strip() else None


def discard_xml(element):
    owner = element.getparent()
    element.clear()
    while element.getprevious() is not None:
        del owner[0]


def simple_lines(path):
    with open_binary(path) as stream:
        for line in stream:
            term = line.decode("utf-8-sig", errors="replace").strip()
            if term:
                yield (term,)


def scowl_legacy(path):
    prefixes = ("english-", "american-", "british-", "canadian-", "australian-", "variant_", "special-")
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            basename = Path(name).name
            if not name.startswith("final/") or not basename.startswith(prefixes) or not basename.rsplit(".", 1)[-1].isdigit():
                continue
            for line in archive.read(name).decode("iso-8859-1").splitlines():
                if line.strip():
                    yield (line.strip(),)


def scowl_current(path):
    # ESDB source rows include level/source prefixes, inflection lists and tags.
    for raw in single_zip_member(path, "/data/scowl-pre.txt"):
        line = raw.decode("utf-8").strip()
        if not line or line.startswith("#") or ": " not in line:
            continue
        _, fields = line.split(": ", 1)
        fields = re.sub(r"\[[^]]*\]|<[^>]*>|\{[^}]*\}|\([^)]*\)", "", fields.partition(" #")[0])
        for entry in re.split(r"[:,|]", fields):
            term = entry.strip(" !+*~?=/")
            if term:
                yield (term,)


def wiktionary(path):
    with open_binary(path) as stream:
        for line in stream:
            item = orjson.loads(line)
            if item.get("lang_code") not in {"en", None} or not item.get("word"):
                continue
            senses = item.get("senses", [])
            topics = sorted({topic for sense in senses for topic in sense.get("topics", []) if isinstance(topic, str)})
            tags = {tag for sense in senses for tag in sense.get("tags", []) if isinstance(tag, str)}
            flags = NEGATIVE_TAGS & tags
            if item.get("pos") == "name":
                flags.add("proper name")
            if senses and all("form-of" in sense.get("tags", []) for sense in senses):
                flags.add("inflected form")
            if tags.intersection({"archaic", "obsolete", "dated"}):
                flags.add("historical usage")
            glosses = [sense["glosses"][0] for sense in senses if sense.get("glosses") and "form-of" not in sense.get("tags", [])]
            if not glosses:
                glosses = [sense["glosses"][0] for sense in senses if sense.get("glosses")]
            yield (item["word"], glosses[0] if glosses else None, item.get("pos"), ";".join(topics), ";".join(sorted(flags)))


def wordnet(path):
    synsets = {}
    entries = []
    with open_binary(path) as stream:
        for _, node in etree.iterparse(stream, tag=("Synset", "LexicalEntry"), no_network=True, load_dtd=False):
            if node.tag == "Synset":
                synsets[node.get("id")] = node.findtext("Definition")
            else:
                lemma = node.find("Lemma")
                if lemma is not None:
                    forms = [x.get("writtenForm") for x in node.iterchildren("Form")]
                    senses = [x.get("synset") for x in node.iterchildren("Sense")]
                    entries.append((lemma.get("writtenForm"), lemma.get("partOfSpeech"), senses, forms))
            discard_xml(node)
    for word, pos, senses, forms in entries:
        if word:
            category = WORDNET_POS.get(pos, pos)
            definition = next((synsets[s] for s in senses if synsets.get(s)), None)
            yield (word, definition, category)
            for form in forms:
                if form:
                    yield (form, definition, category, None, "inflected form")


def princeton(path):
    with tarfile.open(path) as archive:
        for member in archive.getmembers():
            name = Path(member.name).name
            if name.startswith("data.") and name.split(".")[1] in {"noun", "verb", "adj", "adv"}:
                with archive.extractfile(member) as stream:
                    for line in stream:
                        if line.startswith(b" ") or b" | " not in line:
                            continue
                        data, definition = line.decode("utf-8", errors="replace").split(" | ", 1)
                        fields = data.split()
                        for word in fields[4:4 + 2 * int(fields[3], 16):2]:
                            yield (word.replace("_", " "), definition.rstrip(), WORDNET_POS.get(fields[2]))
            elif name.endswith(".exc"):
                with archive.extractfile(member) as stream:
                    for line in stream:
                        for term in line.decode("utf-8", errors="replace").split():
                            yield (term.replace("_", " "),)


def mesh(path):
    with open_binary(path) as stream:
        for _, node in etree.iterparse(stream, tag=("DescriptorRecord", "SupplementalRecord"), no_network=True, load_dtd=False):
            for concept in node.iterfind("./ConceptList/Concept"):
                definition = concept.findtext("ScopeNote")
                for term in concept.iterfind("./TermList/Term/String"):
                    if term.text:
                        yield (term.text, definition, "biomedical term", "biomedicine")
            discard_xml(node)


def fibo(path):
    label = "{http://www.w3.org/2000/01/rdf-schema#}label"
    concept = "{http://www.w3.org/2004/02/skos/core#}"
    lang = "{http://www.w3.org/XML/1998/namespace}lang"
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.endswith(".rdf"):
                continue
            with archive.open(name) as stream:
                root = etree.parse(stream, parser=etree.XMLParser(no_network=True, resolve_entities=False)).getroot()
                for resource in root:
                    definition = resource.findtext(concept + "definition")
                    for term in resource:
                        if term.tag in {label, concept + "altLabel", concept + "prefLabel"} and term.text and term.get(lang, "en").startswith("en"):
                            yield (term.text, definition, "business term", "finance;business")


def rfc(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if match := re.match(r"^\s{3}\$ (.+)$", line.rstrip()):
                term = match[1]
                bare = re.sub(r"\s+\([A-Z0-9.-]+\)$", "", term)
                yield (bare, None, "security term", "cybersecurity;computing")
                if bare != term:
                    yield (term[len(bare) + 2:-1], None, "abbreviation", "cybersecurity;computing")


def linguabase(path):
    columns = ["word", "familiarity_score", "is_mwe"]
    for batch in pq.ParquetFile(path).iter_batches(columns=columns, batch_size=50000):
        for term, familiarity, mwe in zip(*(column.to_pylist() for column in batch.columns)):
            if term:
                yield (term, None, None, None, None, not mwe, None, familiarity)


def subtitles(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            fields = line.rsplit(None, 1)
            if len(fields) == 2 and fields[1].isdigit() and CORPUS_TOKEN.fullmatch(fields[0]):
                yield (fields[0], None, None, None, None, True, None, None, int(fields[1]))


def frequency(_):
    for term, probability in get_frequency_dict("en", "large").items():
        if probability > 0 and CORPUS_TOKEN.fullmatch(term):
            yield (term, None, None, None, None, True, round(9 + math.log10(probability), 2))


def pronunciation(_):
    for term in cmudict.words():
        yield (term, None, None, None, None, None, None, None, None, True)


def goldbook(path):
    with open_binary(path) as stream:
        if path.name.endswith(".xml"):
            for _, node in etree.iterparse(stream, tag="term", no_network=True, load_dtd=False):
                if node.text:
                    yield (node.text, None, "chemical term", "chemistry")
                discard_xml(node)
        else:
            document = orjson.loads(stream.read())
            if not isinstance(document, list):
                raise ValueError("Gold Book JSON must be the complete list of term records")
            for entry in document:
                yield (entry["term"], entry.get("definition"), "chemical term", "chemistry")


READERS = {
    "lines": simple_lines, "scowl": scowl_current, "scowl_legacy": scowl_legacy, "wiktionary": wiktionary,
    "wordnet": wordnet, "princeton_wordnet": princeton, "mesh": mesh, "fibo": fibo, "rfc": rfc,
    "linguabase": linguabase, "frequencywords": subtitles, "wordfreq": frequency, "cmudict": pronunciation,
    "goldbook": goldbook,
}


def prepare_source(source, inputs, staging):
    path = inputs / source["file"] if source.get("file") else None
    if path is not None and not path.is_file():
        return None
    receipt = read_json(receipt_path(inputs, source), {})
    digest = (receipt.get("sha256") or file_hash(path)) if path else {"wordfreq": "3.1.1", "cmudict": cmudict.__version__}[source["id"]]
    key = f"{source['id']}-{LEXICON_VERSION}-{digest[:16]}"
    output = staging / f"{key}.parquet"
    metadata = staging / f"{key}.json"
    if output.is_file() and metadata.is_file():
        return read_json(metadata)
    temporary = output.with_suffix(f".{uuid4().hex}.part")
    count, rejected = 0, 0
    rows = []
    timer = time.monotonic()
    with pq.ParquetWriter(temporary, SCHEMA, compression="zstd") as writer:
        for item in READERS[source["format"]](path):
            raw, definition, category, topics, flags, single, zipf, familiarity, corpus, spoken = (*item, *([None] * (10 - len(item))))
            word = normalize(raw)
            if not word or (source["id"] == "aspell_extended" and len(raw) >= 4 and ROMAN_ONLY.fullmatch(raw)) or "\x00" in raw:
                rejected += 1
                continue
            count += 1
            if single is None:
                single = not bool(SPACE.search(raw))
            rows.append((word, raw, source["id"], source["trust"], clean(definition), clean(category),
                         clean(topics), clean(flags), single, zipf, familiarity, corpus, bool(spoken)))
            if len(rows) == 50000:
                write_batch(writer, rows)
                rows.clear()
        if rows:
            write_batch(writer, rows)
    if count == 0:
        raise ValueError(f"No usable entries parsed from {source['id']}")
    temporary.replace(output)
    data = {"source": source["id"], "file": output.name, "sha256": digest, "records": count,
            "rejected": rejected, "elapsed_seconds": round(time.monotonic() - timer, 3)}
    write_json(metadata, data)
    print(f"{source['id']}: {count:,} lexical rows, {rejected:,} skipped in {data['elapsed_seconds']:.1f}s", flush=True)
    return data


def write_batch(writer, rows):
    columns = [pa.array(values, type=field.type) for values, field in zip(zip(*rows), SCHEMA)]
    writer.write_table(pa.Table.from_arrays(columns, schema=SCHEMA))


def prepare_lexicon(sources, inputs, staging, workers):
    staging.mkdir(parents=True, exist_ok=True)
    jobs = [s for s in sources if s["kind"] == "dictionary"]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = executor.map(lambda source: prepare_source(source, inputs, staging), jobs)
        return [result for result in results if result is not None]


def conflict_names(source, inputs):
    path = inputs / source["file"]
    if not path.is_file():
        return
    fmt = source["format"]
    if fmt == "sec":
        for row in orjson.loads(path.read_bytes()).values():
            yield row["title"], "company"
    elif fmt == "nasdaq":
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="|"):
                if row.get("Security Name"):
                    yield row["Security Name"].split(" - ", 1)[0], "company"
    elif fmt == "uspto":
        with zipfile.ZipFile(path) as archive:
            members = [name for name in archive.namelist() if name.endswith(".csv")]
            if len(members) != 1:
                raise ValueError("Expected a single USPTO case-file CSV")
            with archive.open(members[0]) as member:
                for row in csv.DictReader(io.TextIOWrapper(member, encoding="utf-8-sig", errors="replace")):
                    design = row.get("mark_draw_cd", row.get("mark_drawing_code", ""))
                    mark = row.get("mark_id_char", row.get("mark_identification", ""))
                    if mark and design in {"1", "3", "4", "5"}:
                        yield mark, "historical_us_word_mark"


COMPANY_ENDING = re.compile(r"(?:[\s,]+(?:incorporated|inc\.?|corp(?:oration)?\.?|limited|ltd\.?|llc|plc|sa|ag|nv|company|co\.?))+$", re.I)


def normalized_conflicts(sources, inputs):
    records = set()
    for source in sources:
        if source["kind"] != "conflicts":
            continue
        for title, kind in conflict_names(source, inputs):
            name = COMPANY_ENDING.sub("", title.strip()) if kind == "company" else title
            for spelling in {name, name.replace("-", "")}:
                if label := normalize(spelling):
                    records.add((label, title, kind, source["id"]))
    return sorted(records)
