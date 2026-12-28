//! Image inputs: strict checks before anything is routed, and what an image may cost.
//!
//! Images arrive inline as base64 data URLs. An address on the web is never fetched. Errors
//! name the position and the problem, never the content.

use std::{collections::BTreeMap, io::Cursor, sync::Arc};

use base64::{Engine, engine::general_purpose::STANDARD};
use serde::Deserialize;
use zune_jpeg::JpegDecoder;

use crate::error::RelayError;

/// What one request may carry. The operator sets these; see `docs/configuration.md`.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    pub count: usize,
    pub bytes: usize,
    pub total_bytes: usize,
    pub side: u32,
    pub pixels: u64,
    pub total_pixels: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            count: 10,
            bytes: 5_000_000,
            total_bytes: 14_000_000,
            side: 8000,
            pixels: 25_000_000,
            total_pixels: 50_000_000,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Detail {
    #[default]
    Auto,
    Low,
    High,
    Original,
}

impl Detail {
    pub const NAMES: [&'static str; 4] = ["auto", "low", "high", "original"];

    pub fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "auto" => Self::Auto,
            "low" => Self::Low,
            "high" => Self::High,
            "original" => Self::Original,
            _ => return None,
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Low => "low",
            Self::High => "high",
            Self::Original => "original",
        }
    }
}

/// The facts about an image that routing, estimates and records may use.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Facts {
    pub width: u32,
    pub height: u32,
    pub bytes: usize,
    pub media_type: &'static str,
    pub detail: Detail,
}

/// One checked image. Clones share the data.
#[derive(Clone, PartialEq)]
pub struct Image {
    pub facts: Facts,
    /// Standard base64, as every provider takes it.
    pub data: Arc<str>,
}

impl std::fmt::Debug for Image {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Image({:?})", self.facts) // the content must not reach a log
    }
}

impl Image {
    pub fn data_url(&self) -> String {
        format!("data:{};base64,{}", self.facts.media_type, self.data)
    }
}

/// Counts what a request has used of its limits.
pub struct Budget {
    limits: Limits,
    count: usize,
    bytes: usize,
    pixels: u64,
}

fn invalid(at: &str, problem: &str) -> RelayError {
    RelayError::new(400, "invalid_image", format!("{at}: {problem}")).param(at)
}

fn too_large(at: &str, problem: String) -> RelayError {
    RelayError::new(400, "image_too_large", format!("{at}: {problem}")).param(at)
}

impl Budget {
    pub fn new(limits: Limits) -> Self {
        Self { limits, count: 0, bytes: 0, pixels: 0 }
    }

    /// Checks a data URL. The sizes are compared before the bytes are decoded, and the header
    /// before the pixels.
    pub fn take(&mut self, at: &str, url: &str, detail: Detail) -> Result<Image, RelayError> {
        let l = self.limits;
        self.count += 1;
        if self.count > l.count {
            let problem = format!("a request may hold at most {} images", l.count);
            return Err(RelayError::new(400, "too_many_images", problem).param(at));
        }
        let Some((head, data)) = url.strip_prefix("data:").and_then(|u| u.split_once(',')) else {
            return Err(invalid(
                at,
                "only inline images are supported: send a data URL such as \
                 data:image/png;base64,... Relay never downloads an address",
            )
            .details(serde_json::json!({"supported": ["image/jpeg", "image/png"]})));
        };
        let media_type = match head.to_ascii_lowercase().as_str() {
            "image/png;base64" => "image/png",
            "image/jpeg;base64" | "image/jpg;base64" => "image/jpeg",
            _ => {
                let problem = "only base64 data of type image/jpeg or image/png is supported";
                return Err(RelayError::new(
                    400,
                    "unsupported_image_type",
                    format!("{at}: {problem}"),
                )
                .param(at));
            }
        };
        let expected = data.len() / 4 * 3;
        if expected > l.bytes + 2 {
            return Err(too_large(at, format!("an image may have at most {} bytes", l.bytes)));
        }
        if self.bytes + expected > l.total_bytes + 2 {
            let problem = format!("all images together may have {} bytes", l.total_bytes);
            return Err(too_large(at, problem));
        }
        let raw = STANDARD.decode(data).map_err(|_| invalid(at, "the data is not valid base64"))?;
        self.bytes += raw.len();
        let (width, height) = match media_type {
            "image/png" => png_size(&raw),
            _ => jpeg_size(&raw),
        }
        .map_err(|problem| invalid(at, problem))?;
        let pixels = u64::from(width) * u64::from(height);
        self.pixels += pixels;
        if width > l.side || height > l.side {
            return Err(too_large(at, format!("a side may have at most {} pixels", l.side)));
        }
        if pixels > l.pixels {
            return Err(too_large(at, format!("an image may have at most {} pixels", l.pixels)));
        }
        if self.pixels > l.total_pixels {
            let problem = format!("all images together may have {} pixels", l.total_pixels);
            return Err(too_large(at, problem));
        }
        match media_type {
            "image/png" => png_content(&raw),
            _ => jpeg_content(&raw),
        }
        .map_err(|problem| invalid(at, problem))?;
        let facts = Facts { width, height, bytes: raw.len(), media_type, detail };
        Ok(Image { facts, data: data.into() })
    }
}

const NOT_PNG: &str = "the data is not a readable PNG image";
const NOT_JPEG: &str = "the data is not a readable JPEG image";

fn png_reader(raw: &[u8]) -> Result<png::Reader<Cursor<&[u8]>>, &'static str> {
    // Row buffers and metadata only: the pixels are never held.
    let limits = png::Limits { bytes: 4 * 1024 * 1024 };
    let mut decoder = png::Decoder::new_with_limits(Cursor::new(raw), limits);
    decoder.set_ignore_text_chunk(true);
    decoder.set_ignore_iccp_chunk(true);
    decoder.read_info().map_err(|_| NOT_PNG)
}

fn png_size(raw: &[u8]) -> Result<(u32, u32), &'static str> {
    let reader = png_reader(raw)?;
    if reader.info().is_animated() {
        return Err("animated images are not supported");
    }
    Ok(reader.info().size())
}

/// Reads every row, which checks the compressed data and its checksums.
fn png_content(raw: &[u8]) -> Result<(), &'static str> {
    let mut reader = png_reader(raw)?;
    while reader.next_row().map_err(|_| NOT_PNG)?.is_some() {}
    reader.finish().map_err(|_| NOT_PNG)
}

fn jpeg_size(raw: &[u8]) -> Result<(u32, u32), &'static str> {
    let mut decoder = JpegDecoder::new(zune_jpeg::zune_core::bytestream::ZCursor::new(raw));
    decoder.decode_headers().map_err(|_| NOT_JPEG)?;
    let info = decoder.info().ok_or(NOT_JPEG)?;
    if info.width == 0 || info.height == 0 {
        return Err(NOT_JPEG);
    }
    Ok((u32::from(info.width), u32::from(info.height)))
}

/// Walks the segments to the end marker. The pixels are not decoded: that would need memory for
/// the whole image, and the provider does it anyway.
fn jpeg_content(raw: &[u8]) -> Result<(), &'static str> {
    let (mut at, mut scans) = (2, 0);
    loop {
        // Between segments there may be fill bytes.
        while raw.get(at) == Some(&0xff) && raw.get(at + 1) == Some(&0xff) {
            at += 1;
        }
        if raw.get(at) != Some(&0xff) {
            return Err(NOT_JPEG);
        }
        let marker = *raw.get(at + 1).ok_or(NOT_JPEG)?;
        at += 2;
        match marker {
            0xd9 => return if scans > 0 { Ok(()) } else { Err(NOT_JPEG) },
            0x01 | 0xd0..=0xd7 => continue,
            _ => {}
        }
        let length = raw.get(at..at + 2).ok_or(NOT_JPEG)?;
        let length = usize::from(u16::from_be_bytes([length[0], length[1]]));
        if length < 2 || at + length > raw.len() {
            return Err(NOT_JPEG);
        }
        at += length;
        if marker == 0xda {
            scans += 1;
            // Compressed data runs to the next marker that is not a stuffed byte or a restart.
            loop {
                let step = raw[at..].iter().position(|b| *b == 0xff).ok_or(NOT_JPEG)?;
                at += step;
                match raw.get(at + 1) {
                    Some(0x00 | 0xd0..=0xd7) => at += 2,
                    Some(_) => break,
                    None => return Err("the JPEG image is cut off"),
                }
            }
        }
    }
}

/// How many input tokens an image can cost on a model, and what the model accepts.
///
/// Stored with the model as JSON. Without one, a priced model takes no images, because a budget
/// could not be enforced.
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Rule {
    #[serde(flatten)]
    pub count: Count,
    /// "documented": the provider's formula. "bound": an upper limit chosen with a margin.
    #[serde(default = "bound")]
    pub basis: String,
    /// Detail settings the model accepts besides "auto".
    #[serde(default)]
    pub details: Vec<String>,
    #[serde(default)]
    pub max_images: Option<usize>,
    #[serde(default)]
    pub max_side: Option<u32>,
}

fn bound() -> String {
    "bound".into()
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(tag = "method", rename_all = "snake_case")]
pub enum Count {
    /// Squares of `size` pixels, at most `max` of them, times `percent` / 100.
    Patches { size: u32, max: i64, percent: i64 },
    /// The same for every image.
    Fixed { tokens: i64 },
}

impl Rule {
    pub fn parse(raw: &serde_json::Value) -> Option<Self> {
        let rule: Self = serde_json::from_value(raw.clone()).ok()?;
        let sound = match rule.count {
            Count::Patches { size, max, percent } => size > 0 && max > 0 && percent > 0,
            Count::Fixed { tokens } => tokens > 0,
        };
        sound.then_some(rule)
    }

    /// Providers shrink images but never enlarge them, so this is not exceeded.
    pub fn tokens(&self, image: &Facts) -> i64 {
        match self.count {
            Count::Fixed { tokens } => tokens,
            Count::Patches { size, max, percent } => {
                let squares =
                    i64::from(image.width.div_ceil(size)) * i64::from(image.height.div_ceil(size));
                (squares.min(max) * percent + 99) / 100
            }
        }
    }
}

/// What a request's images look like, for its record.
pub fn summary(images: &[Facts]) -> BTreeMap<&'static str, serde_json::Value> {
    if images.is_empty() {
        return BTreeMap::new();
    }
    let mut types: Vec<_> = images.iter().map(|i| i.media_type).collect();
    types.sort_unstable();
    types.dedup();
    BTreeMap::from([
        ("image_count", images.len().into()),
        ("image_bytes", images.iter().map(|i| i.bytes).sum::<usize>().into()),
        ("image_types", types.into()),
    ])
}

#[cfg(test)]
pub mod tests {
    use serde_json::json;

    use super::*;

    pub fn png(width: u32, height: u32) -> Vec<u8> {
        let mut out = Vec::new();
        let mut encoder = png::Encoder::new(&mut out, width, height);
        encoder.set_color(png::ColorType::Grayscale);
        let mut writer = encoder.write_header().unwrap();
        writer.write_image_data(&vec![7; (width * height) as usize]).unwrap();
        writer.finish().unwrap();
        out
    }

    /// 8 x 8 grey, baseline, written by Pillow.
    pub const JPEG: &[u8] = include_bytes!("../tests/fixtures/grey.jpg");

    pub fn url(kind: &str, raw: &[u8]) -> String {
        format!("data:{kind};base64,{}", STANDARD.encode(raw))
    }

    fn check(url: &str, limits: Limits) -> Result<Facts, &'static str> {
        Budget::new(limits).take("x", url, Detail::Auto).map(|i| i.facts).map_err(|e| e.code)
    }

    #[test]
    fn real_images_are_measured() {
        let l = Limits::default();
        let found = check(&url("image/png", &png(40, 30)), l).unwrap();
        assert_eq!((found.width, found.height), (40, 30));
        let found = check(&url("image/jpeg", JPEG), l).unwrap();
        assert_eq!((found.width, found.height, found.bytes), (8, 8, JPEG.len()));
    }

    #[test]
    fn everything_else_is_refused_without_repeating_it() {
        let l = Limits::default();
        let whole = png(40, 30);
        let mut damaged = whole.clone();
        let middle = damaged.len() / 2;
        damaged[middle] ^= 0x55;
        let cases = [
            ("https://example.com/a.png".to_owned(), "invalid_image"),
            ("file-abc".to_owned(), "invalid_image"),
            (url("image/svg+xml", b"<svg/>"), "unsupported_image_type"),
            (url("image/gif", b"GIF89a"), "unsupported_image_type"),
            (url("image/webp", b"RIFF"), "unsupported_image_type"),
            ("data:image/png;base64,***".to_owned(), "invalid_image"),
            ("data:image/png,abc".to_owned(), "unsupported_image_type"),
            (url("image/png", JPEG), "invalid_image"), // not what it says it is
            (url("image/jpeg", &whole), "invalid_image"),
            (url("image/png", &whole[..whole.len() - 20]), "invalid_image"),
            (url("image/png", &damaged), "invalid_image"),
            (url("image/jpeg", &JPEG[..JPEG.len() - 2]), "invalid_image"),
            (url("image/png", b""), "invalid_image"),
        ];
        for (url, code) in cases {
            let error = Budget::new(l).take("input.0", &url, Detail::Auto).unwrap_err();
            assert_eq!(error.code, code, "{}", &url[..url.len().min(30)]);
            let data = url.split_once(',').map_or("example.com", |u| u.1);
            assert!(data.len() < 4 || !error.message.contains(data));
        }
    }

    #[test]
    fn animated_png_is_refused() {
        let mut out = Vec::new();
        let mut encoder = png::Encoder::new(&mut out, 2, 2);
        encoder.set_color(png::ColorType::Grayscale);
        encoder.set_animated(2, 0).unwrap();
        let mut writer = encoder.write_header().unwrap();
        writer.write_image_data(&[0; 4]).unwrap();
        writer.write_image_data(&[1; 4]).unwrap();
        writer.finish().unwrap();
        assert_eq!(check(&url("image/png", &out), Limits::default()), Err("invalid_image"));
    }

    #[test]
    fn limits_hold_for_one_image_and_for_all() {
        let image = url("image/png", &png(100, 50));
        let with = |change: fn(&mut Limits)| {
            let mut l = Limits::default();
            change(&mut l);
            l
        };
        let large = Err("image_too_large");
        assert_eq!(check(&image, with(|l| l.side = 99)), large);
        assert_eq!(check(&image, with(|l| l.pixels = 4999)), large);
        assert_eq!(check(&image, with(|l| l.bytes = 20)), large);
        let twice = |l: Limits| {
            let mut budget = Budget::new(l);
            budget.take("a", &image, Detail::Auto).unwrap();
            budget.take("b", &image, Detail::Auto).unwrap_err().code
        };
        assert_eq!(twice(with(|l| l.count = 1)), "too_many_images");
        assert_eq!(twice(with(|l| l.total_pixels = 9999)), "image_too_large");
        let size = png(100, 50).len();
        assert_eq!(
            twice(Limits { total_bytes: size * 2 - 5, ..Limits::default() }),
            "image_too_large"
        );
    }

    #[test]
    fn tokens_follow_the_rule_and_not_the_size_of_the_data() {
        let image = |width, height| Facts {
            width,
            height,
            bytes: 9_000_000,
            media_type: "image/png",
            detail: Detail::Auto,
        };
        let documented = json!({"method": "patches", "size": 28, "max": 4784, "percent": 100});
        let rule = Rule::parse(&documented).unwrap();
        assert_eq!(rule.tokens(&image(1000, 1000)), 36 * 36);
        assert_eq!(rule.tokens(&image(8000, 8000)), 4784);
        let fixed = Rule::parse(&json!({"method": "fixed", "tokens": 2240})).unwrap();
        assert_eq!(fixed.tokens(&image(1, 1)), 2240);
        for bad in [
            json!({}),
            json!({"method": "fixed", "tokens": 0}),
            json!({"method": "patches", "size": 0, "max": 1, "percent": 1}),
        ] {
            assert_eq!(Rule::parse(&bad), None, "{bad}");
        }
    }
}
