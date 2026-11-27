use flate2::read::MultiGzDecoder;
use memchr::memchr;
use rustc_hash::{FxHashMap, FxHashSet};
use std::env;
use std::error::Error;
use std::fs::File;
use std::io::{self, BufRead, BufReader, BufWriter, Read, Write};
use std::path::Path;
use std::time::Instant;

const BUFFER: usize = 1 << 20;

fn reader(path: &str) -> io::Result<BufReader<Box<dyn Read>>> {
    let mut raw = BufReader::with_capacity(BUFFER, File::open(path)?);
    let head = raw.fill_buf()?;
    let input: Box<dyn Read> = if head.starts_with(&[0x1f, 0x8b]) {
        Box::new(MultiGzDecoder::new(raw))
    } else if head.starts_with(&[0x28, 0xb5, 0x2f, 0xfd]) {
        Box::new(zstd::Decoder::with_buffer(raw)?)
    } else {
        Box::new(raw)
    };
    Ok(BufReader::with_capacity(BUFFER, input))
}

fn trim_end(mut value: &[u8]) -> &[u8] {
    while matches!(value.last(), Some(b'\r' | b'\n' | b' ' | b'\t')) {
        value = &value[..value.len() - 1];
    }
    value
}

fn field(line: &[u8], separator: u8, column: usize) -> Option<&[u8]> {
    line.split(|&byte| byte == separator).nth(column)
}

fn zone_owner(line: &[u8]) -> Option<&[u8]> {
    if line.first()?.is_ascii_whitespace() || matches!(line.first(), Some(b';' | b'$')) {
        return None;
    }
    let mut tokens = line.split(|b| b.is_ascii_whitespace()).filter(|x| !x.is_empty());
    let owner = tokens.next()?;
    // CZDS's canonical format has an explicit owner and NS/DS type per line.
    for token in tokens {
        if token.eq_ignore_ascii_case(b"NS") || token.eq_ignore_ascii_case(b"DS") {
            return Some(owner);
        }
        if token.starts_with(b";") || token.contains(&b'.') {
            break;
        }
    }
    None
}

fn domain<'a>(line: &'a [u8], format: &str) -> Option<(&'a [u8], &'a [u8])> {
    let line = trim_end(line);
    let result = match format {
        "cc_vertices" => field(line, b'\t', 1)?,
        "rank_csv" => field(line, b',', 1)?,
        "majestic" => field(line, b',', 2)?,
        "zone" => zone_owner(line)?,
        _ => line,
    };
    let name = result.strip_suffix(b".").unwrap_or(result);
    if name.len() > 127 || matches!(name.first(), None | Some(b'#' | b';')) {
        return None;
    }
    let split = memchr(b'.', name)?;
    let left = &name[..split];
    let right = &name[split + 1..];
    if format == "cc_vertices" {
        Some((right, left))
    } else {
        Some((left, right))
    }
}

fn valid_label(label: &[u8]) -> bool {
    !label.is_empty() && label.len() <= 63
        && label.first() != Some(&b'-') && label.last() != Some(&b'-')
        && label.iter().all(|&b| b.is_ascii_alphanumeric() || b == b'-')
}

fn scan(labels: &FxHashSet<Box<[u8]>>, spec: &[&str]) -> Result<(), Box<dyn Error>> {
    let [source, format, extensions, path, output] = spec else {
        return Err("Each manifest row requires ID, format, extensions, input and output".into());
    };
    if !matches!(*format, "cc_vertices" | "rank_csv" | "majestic" | "zone" | "domains") {
        return Err(format!("Unsupported scan format: {format}").into());
    }
    let start = Instant::now();
    let keys: Vec<&[u8]> = extensions.split(',').map(str::as_bytes).collect();
    let mut counts = vec![[0u64; 2]; keys.len()];
    let mut input = reader(path)?;
    let output_path = Path::new(output);
    let tmp = output_path.with_extension("part");
    let mut writer = BufWriter::with_capacity(BUFFER, File::create(&tmp)?);
    let mut line = Vec::with_capacity(1024);
    let mut label_bytes = Vec::with_capacity(63);
    let mut totals = [0u64; 2];
    // Lowercase zone files and observation lists are the norm. Uppercase owners still match.
    loop {
        line.clear();
        let size = input.read_until(b'\n', &mut line)?;
        if size == 0 {
            break;
        }
        totals[0] += 1;
        totals[1] += size as u64;
        let Some((label, extension)) = domain(&line, format) else { continue };
        let Some(index) = keys.iter().position(|k| extension.eq_ignore_ascii_case(k)) else { continue };
        if !valid_label(label) {
            continue;
        }
        counts[index][0] += 1;
        let label = if label.iter().any(u8::is_ascii_uppercase) {
            label_bytes.clear();
            label_bytes.extend(label.iter().map(u8::to_ascii_lowercase));
            &label_bytes
        } else {
            label
        };
        if !labels.contains(label) {
            continue;
        }
        counts[index][1] += 1;
        writer.write_all(label)?;
        writer.write_all(b"\t")?;
        writer.write_all(keys[index])?;
        writer.write_all(b"\n")?;
    }
    writer.flush()?;
    drop(writer);
    // The caller uses a new content-addressed path for every input revision.
    std::fs::rename(&tmp, output_path)?;
    for (index, extension) in keys.iter().enumerate() {
        println!("{}\t{}\t{}\t{}\t{}\t{}\t{:.4}", source,
                 String::from_utf8_lossy(extension), totals[0], totals[1], counts[index][0],
                 counts[index][1], start.elapsed().as_secs_f64());
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn Error>> {
    let args: Vec<String> = env::args().collect();
    if args.len() != 4 {
        return Err("Usage: dictionary-domain-scan LABELS MANIFEST EXPECTED_LABEL_COUNT".into());
    }
    let start = Instant::now();
    let mut labels = FxHashSet::default();
    let mut stats = FxHashMap::default();
    labels.reserve(args[3].parse()?);
    let mut source = reader(&args[1])?;
    let mut line = Vec::with_capacity(130);
    while source.read_until(b'\n', &mut line)? != 0 {
        let label = trim_end(&line);
        if valid_label(label) {
            labels.insert(Box::from(label));
        }
        line.clear();
    }
    eprintln!("Loaded {} unique valid labels in {:.2}s", labels.len(), start.elapsed().as_secs_f64());
    for spec in BufReader::new(File::open(&args[2])?).lines() {
        let spec = spec?;
        let fields: Vec<&str> = spec.split('\t').collect();
        if let Err(error) = scan(&labels, &fields) {
            stats.insert(fields.first().copied().unwrap_or("unknown").to_string(), error);
        }
    }
    if !stats.is_empty() {
        for (source, error) in stats {
            eprintln!("{source}: {error}");
        }
        std::process::exit(1);
    }
    Ok(())
}
