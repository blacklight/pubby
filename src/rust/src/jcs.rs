//! RFC 8785 JSON Canonicalization Scheme (JCS).
//!
//! Produces the canonical serialization used by FEP-8b32 Object
//! Integrity Proofs (`eddsa-jcs-2022`): object keys sorted by UTF-16
//! code units, minimal string escaping, and numbers serialized the way
//! ECMAScript `Number::toString` does.
//!
//! The Python SDK uses the `jcs` package for the same transform; the
//! test vectors in [`tests`] are shared with it to keep the two
//! implementations byte-identical.

use serde_json::Value;

use crate::error::{ActivityPubError, Result};

/// The largest integer magnitude ECMAScript numbers represent exactly.
const MAX_SAFE_INTEGER: i64 = 9_007_199_254_740_991; // 2^53 - 1

/// Serialize `value` to its RFC 8785 canonical JSON form.
pub fn canonicalize(value: &Value) -> Result<String> {
    let mut out = String::new();
    write_value(value, &mut out)?;
    Ok(out)
}

fn write_value(value: &Value, out: &mut String) -> Result<()> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(n) => out.push_str(&serialize_number(n)?),
        Value::String(s) => write_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_value(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            // Keys sorted by UTF-16 code unit sequence (RFC 8785 §3.2.3).
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort_by_key(|k| k.encode_utf16().collect::<Vec<_>>());
            out.push('{');
            for (i, key) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_string(key, out);
                out.push(':');
                write_value(&map[*key], out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

/// JSON string escaping per RFC 8785 §3.2.2.2: only the mandated
/// short escapes and `\u00xx` for the remaining control characters;
/// every other code point is emitted literally as UTF-8.
fn write_string(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{8}' => out.push_str("\\b"),
            '\u{9}' => out.push_str("\\t"),
            '\u{A}' => out.push_str("\\n"),
            '\u{C}' => out.push_str("\\f"),
            '\u{D}' => out.push_str("\\r"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// ECMAScript `Number::toString` semantics (RFC 8785 §3.2.2.3).
fn serialize_number(n: &serde_json::Number) -> Result<String> {
    // Integers within the double-exact range print as plain digits —
    // exactly what ECMAScript produces for them.
    if let Some(i) = n.as_i64() {
        if i.abs() <= MAX_SAFE_INTEGER {
            return Ok(i.to_string());
        }
    }
    if let Some(u) = n.as_u64() {
        if u <= (MAX_SAFE_INTEGER as u64) {
            return Ok(u.to_string());
        }
    }

    // Everything else goes through f64: out-of-safe-range integers
    // (which JSON producers should not emit under JCS) and all floats.
    let f = n.as_f64().ok_or_else(|| {
        ActivityPubError::InvalidValue("number without a double representation".into())
    })?;
    Ok(format_f64(f))
}

/// ES6 double-to-string: shortest round-trip digits, positional form
/// for magnitudes in [1e-6, 1e21), scientific form elsewhere.
fn format_f64(f: f64) -> String {
    if f == 0.0 {
        // Covers -0.0 too: ECMAScript String(-0) is "0".
        return "0".to_string();
    }
    // Rust's LowerExp for f64 yields the shortest round-trip digits,
    // e.g. "1.5e-7", "1e21", "-2.5e3".
    let sci = format!("{:e}", f);
    let (mantissa, exp) = sci.split_once('e').unwrap_or((sci.as_str(), "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let negative = mantissa.starts_with('-');
    let digits: String = mantissa
        .trim_start_matches('-')
        .chars()
        .filter(|c| c.is_ascii_digit())
        .collect();
    let k = digits.len() as i32;
    // ES6 notation: value = digits × 10^(n − k).
    let n = exp + 1;

    let mut out = String::new();
    if negative {
        out.push('-');
    }
    if k <= n && n <= 21 {
        out.push_str(&digits);
        for _ in 0..(n - k) {
            out.push('0');
        }
    } else if n > 0 && n <= 21 {
        out.push_str(&digits[..n as usize]);
        out.push('.');
        out.push_str(&digits[n as usize..]);
    } else if n > -6 && n <= 0 {
        out.push_str("0.");
        for _ in 0..(-n) {
            out.push('0');
        }
        out.push_str(&digits);
    } else {
        // Exponential form: d[.ddd]e±X, exponent = n − 1.
        out.push_str(&digits[..1]);
        if k > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        let e = n - 1;
        if e >= 0 {
            out.push_str(&format!("e+{e}"));
        } else {
            out.push_str(&format!("e{e}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Vectors from RFC 8785 §3.2.2.3 / Appendix B plus the shared
    /// Python-SDK vectors (see `tests/test_proofs.py`).
    #[test]
    fn number_serialization() {
        assert_eq!(canonicalize(&json!(0)).unwrap(), "0");
        assert_eq!(canonicalize(&json!(1)).unwrap(), "1");
        assert_eq!(canonicalize(&json!(-1)).unwrap(), "-1");
        assert_eq!(canonicalize(&json!(1.0)).unwrap(), "1");
        assert_eq!(canonicalize(&json!(1.00000)).unwrap(), "1");
        assert_eq!(
            canonicalize(&json!(9007199254740992.0)).unwrap(),
            "9007199254740992"
        );
        assert_eq!(
            canonicalize(&json!(9007199254740991i64)).unwrap(),
            "9007199254740991"
        );
        assert_eq!(canonicalize(&json!(1e21)).unwrap(), "1e+21");
        assert_eq!(canonicalize(&json!(1e-7)).unwrap(), "1e-7");
        assert_eq!(canonicalize(&json!(1.5e-7)).unwrap(), "1.5e-7");
        assert_eq!(canonicalize(&json!(1e-6)).unwrap(), "0.000001");
        assert_eq!(canonicalize(&json!(123.456)).unwrap(), "123.456");
        assert_eq!(
            canonicalize(&json!(333333333.33333329)).unwrap(),
            "333333333.3333333"
        );
        assert_eq!(canonicalize(&json!(-0.0)).unwrap(), "0");
        assert_eq!(canonicalize(&json!(1e20)).unwrap(), "100000000000000000000");
        assert_eq!(canonicalize(&json!(1e-27)).unwrap(), "1e-27");
    }

    #[test]
    fn string_escaping() {
        assert_eq!(
            canonicalize(&json!("we \u{2764} Rust")).unwrap(),
            "\"we ❤ Rust\""
        );
        assert_eq!(
            canonicalize(&json!("\u{8}\u{9}\u{A}\u{C}\u{D}\"\u{5C}")).unwrap(),
            "\"\\b\\t\\n\\f\\r\\\"\\\\\""
        );
        assert_eq!(
            canonicalize(&json!("\u{1}\u{1f}")).unwrap(),
            "\"\\u0001\\u001f\""
        );
        assert_eq!(canonicalize(&json!("\u{7f}")).unwrap(), "\"\u{7f}\"");
    }

    #[test]
    fn key_ordering_is_utf16() {
        // U+FFFD sorts *after* U+10000 in UTF-16 code unit order (the
        // surrogate lead 0xD800 < 0xFFFD) but *before* it in UTF-8 byte
        // order — the canonical JCS order is the UTF-16 one.
        let doc = json!({"m": 1, "\u{FFFD}": 2, "\u{10000}": 3});
        assert_eq!(canonicalize(&doc).unwrap(), "{\"m\":1,\"𐀀\":3,\"�\":2}");
    }

    #[test]
    fn nested_structure() {
        let doc = json!({
            "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 0.000000000000000000000000001],
            "answer": {"everything": 42},
            "unicode": "üniçode ✓",
        });
        assert_eq!(
            canonicalize(&doc).unwrap(),
            "{\"answer\":{\"everything\":42},\"numbers\":[333333333.3333333,1e+30,4.5,0.002,1e-27],\"unicode\":\"üniçode ✓\"}"
        );
    }
}
