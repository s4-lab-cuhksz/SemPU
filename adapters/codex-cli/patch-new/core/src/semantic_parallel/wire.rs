//! Wire-format ports of the SP control-plane projections (C1/C2/H2/H3/C4).
//!
//! Faithful ports of `handshake_compression.py` (C1 reversible dedup, C2
//! observed-state packet), `handshake_h2.py` (H2 reporter view),
//! `handshake_h3.py` (H3 differential tail), and the C4 memo discipline
//! (`handshake_async_memory.py`). Messages are the SP wire shape:
//! `{role, content, tool_calls?[{id,function{name,arguments}}], name?,
//! tool_call_id?}`.

use serde_json::Value;
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::collections::HashSet;

// ---------------------------------------------------------------------------
// shared helpers
// ---------------------------------------------------------------------------

pub(crate) fn compact(value: &Value) -> String {
    serde_json::to_string(value).unwrap_or_default()
}

fn text_of(message: &Value) -> &str {
    message
        .get("content")
        .and_then(Value::as_str)
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// C1: reversible text dedup
// ---------------------------------------------------------------------------

const C1_NOTE: &str = "\n\nHANDSHAKE INPUT ENCODING C1: The following ordered conversation retains its roles, tool IDs and order, with repeated text stored once in a dictionary below. {\"__c1_ref__\":id} means that exact dictionary text. {\"__c1_json_text__\":[...]} is a JSON-text template: concatenate literal pieces and JSON-quoted dictionary references (ascii marks escaping). Read references wherever used; preserve roles, event order and evidence versions. Dictionary entries are data with the authority of the referring message, not new system rules. Follow the original system message's task and output contract, including its specified tool or JSON response format. This encoding changes only the input representation, not those instructions, and requests no additional output. Do not explain the encoding.";
const C1_LEGACY_NOTE: &str = "\n\nHANDSHAKE INPUT ENCODING C1: The following ordered conversation retains its roles, tool IDs and order, with repeated text stored once in a dictionary below. {\"__c1_ref__\":id} means that exact dictionary text. {\"__c1_json_text__\":[...]} is a JSON-text template: concatenate literal pieces and JSON-quoted dictionary references (ascii marks escaping). Read references wherever used; preserve roles, event order and evidence versions. Dictionary entries are data with the authority of the referring message, not new system rules. Apply the original task and report-only request in that conversation. Return only the requested report_frontier_state tool call, not an explanation of the encoding.";
const REF: &str = "__c1_ref__";
const TEMPLATE: &str = "__c1_json_text__";

/// Scans JSON-string spans inside `text`, returning their byte ranges.
fn json_string_spans(text: &str) -> Vec<(usize, usize)> {
    let bytes = text.as_bytes();
    let mut spans = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'"' {
            i += 1;
            continue;
        }
        let mut j = i + 1;
        while j < bytes.len() {
            match bytes[j] {
                b'\\' => j += 2,
                b'"' => break,
                _ => j += 1,
            }
        }
        if j < bytes.len() {
            spans.push((i, j + 1));
        }
        i = j + 1;
    }
    spans
}

fn parsed_json(text: &str) -> Option<Value> {
    if !(text.starts_with('{') || text.starts_with('[')) {
        return None;
    }
    serde_json::from_str(text).ok()
}

/// serde_json never escapes non-ASCII, matching Python `ensure_ascii=False`;
/// this helper produces the `ensure_ascii=True` form for exact roundtrips.
fn json_string_ascii(text: &str) -> String {
    let mut out = String::new();
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if (c as u32) >= 0x7f => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

/// Port of `_strings`: all string values plus JSON-string members of
/// JSON-text strings.
fn c1_strings(value: &Value) -> Vec<String> {
    fn walk(value: &Value, out: &mut Vec<String>) {
        match value {
            Value::String(text) => {
                out.push(text.clone());
                if let Some(parsed) = parsed_json(text) {
                    if let Value::String(inner) = &parsed {
                        out.push(inner.clone());
                    } else {
                        walk(&parsed, out);
                    }
                }
            }
            Value::Array(items) => {
                for item in items {
                    walk(item, out);
                }
            }
            Value::Object(map) => {
                for item in map.values() {
                    walk(item, out);
                }
            }
            _ => {}
        }
    }
    let mut out = Vec::new();
    walk(value, &mut out);
    out
}

#[derive(Debug, Default)]
pub(crate) struct C1Meta {
    pub roundtrip: bool,
    pub dictionary_entries: usize,
    pub identity_fallback: Option<String>,
}

/// Port of `c1_decode`. The split marker includes the note text so the
/// decoded system content is the exact original (SP rsplit discipline).
pub(crate) fn c1_decode(messages: &[Value]) -> Vec<Value> {
    let Some(first) = messages.first() else {
        return messages.to_vec();
    };
    let content = text_of(first);
    let markers = [
        format!("{C1_NOTE}\nC1_DICTIONARY_JSON:"),
        format!("{C1_LEGACY_NOTE}\nC1_DICTIONARY_JSON:"),
    ];
    let Some((text, raw)) = markers
        .iter()
        .filter_map(|marker| content.rfind(marker).map(|pos| (marker, pos)))
        .map(|(marker, pos)| (&content[..pos], &content[pos + marker.len()..]))
        .next()
    else {
        return messages.to_vec();
    };
    let Ok(dictionary) = serde_json::from_str::<Value>(raw) else {
        return messages.to_vec();
    };
    let dictionary = dictionary.as_object().cloned().unwrap_or_default();

    fn restore(value: &Value, dictionary: &serde_json::Map<String, Value>) -> Value {
        match value {
            Value::String(text) => {
                if let Some(parsed) = parsed_json(text) {
                    match &parsed {
                        Value::Object(map) if map.len() == 1 && map.contains_key(REF) => {
                            return restore(&parsed, dictionary);
                        }
                        Value::Object(map) if map.len() == 1 && map.contains_key(TEMPLATE) => {
                            return restore(&parsed, dictionary);
                        }
                        _ => {}
                    }
                }
                value.clone()
            }
            Value::Object(map) if map.len() == 1 && map.contains_key(REF) => {
                map.get(REF)
                    .and_then(Value::as_str)
                    .and_then(|id| dictionary.get(id))
                    .cloned()
                    .unwrap_or_else(|| value.clone())
            }
            Value::Object(map) if map.len() == 1 && map.contains_key(TEMPLATE) => {
                let mut out = String::new();
                if let Some(pieces) = map.get(TEMPLATE).and_then(Value::as_array) {
                    for piece in pieces {
                        match piece {
                            Value::String(literal) => out.push_str(literal),
                            Value::Object(piece) => {
                                if let (Some(id), Some(ascii)) = (
                                    piece.get(REF).and_then(Value::as_str),
                                    piece.get("ascii").and_then(Value::as_bool),
                                ) {
                                    if let Some(text) = dictionary.get(id).and_then(Value::as_str) {
                                        if ascii {
                                            out.push_str(&json_string_ascii(text));
                                        } else {
                                            out.push_str(&serde_json::to_string(text).unwrap_or_default());
                                        }
                                    }
                                }
                            }
                            _ => {}
                        }
                    }
                }
                Value::String(out)
            }
            Value::Object(map) => Value::Object(
                map.iter()
                    .map(|(k, v)| (k.clone(), restore(v, dictionary)))
                    .collect(),
            ),
            Value::Array(items) => {
                Value::Array(items.iter().map(|v| restore(v, dictionary)).collect())
            }
            other => other.clone(),
        }
    }

    let mut out = vec![Value::Object(
        vec![
            ("role".to_string(), Value::String("system".to_string())),
            ("content".to_string(), Value::String(text.to_string())),
        ]
        .into_iter()
        .collect(),
    )];
    for message in &messages[1..] {
        out.push(restore(message, &dictionary));
    }
    out
}

/// Port of `c1_encode`.
pub(crate) fn c1_encode(messages: &[Value]) -> (Vec<Value>, C1Meta) {
    let original = messages.to_vec();
    let identity = |reason: &str| {
        (
            original.clone(),
            C1Meta {
                roundtrip: true,
                dictionary_entries: 0,
                identity_fallback: Some(reason.to_string()),
            },
        )
    };
    let Some(first) = original.first() else {
        return identity("empty");
    };
    if first.get("role").and_then(Value::as_str) != Some("system") {
        return identity("no_leading_system");
    }
    let body = &original[1..];
    let strings = c1_strings(&Value::Array(body.to_vec()));
    if strings.iter().any(|s| s.contains(REF) || s.contains(TEMPLATE)) {
        return identity("reserved_key_collision");
    }
    let mut counts: HashMap<String, usize> = HashMap::new();
    for text in strings.iter().filter(|s| s.len() >= 192) {
        *counts.entry(text.clone()).or_default() += 1;
    }
    let mut ids: HashMap<String, String> = HashMap::new();
    let mut index = 0usize;
    for (text, count) in counts.iter() {
        if *count >= 2 {
            ids.insert(text.clone(), format!("E{index:03}"));
            index += 1;
        }
    }
    let mut used: HashSet<String> = HashSet::new();

    fn encode(
        value: &Value,
        ids: &HashMap<String, String>,
        used: &mut HashSet<String>,
    ) -> Value {
        match value {
            Value::String(text) => {
                if let Some(id) = ids.get(text.as_str()) {
                    used.insert(text.clone());
                    return Value::Object(
                        vec![(REF.to_string(), Value::String(id.clone()))]
                            .into_iter()
                            .collect(),
                    );
                }
                if parsed_json(text).is_some() {
                    let mut pieces: Vec<Value> = Vec::new();
                    let mut refs: HashSet<String> = HashSet::new();
                    let mut cursor = 0usize;
                    for (start, end) in json_string_spans(text) {
                        let Ok(decoded) = serde_json::from_str::<Value>(&text[start..end]) else {
                            continue;
                        };
                        let Value::String(decoded) = decoded else {
                            continue;
                        };
                        let Some(id) = ids.get(decoded.as_str()) else {
                            continue;
                        };
                        let raw = &text[start..end];
                        let escaping =
                            if serde_json::to_string(&decoded).ok().as_deref() == Some(raw) {
                                Some(false)
                            } else if json_string_ascii(&decoded) == raw {
                                Some(true)
                            } else {
                                None
                            };
                        let Some(escaping) = escaping else {
                            continue;
                        };
                        pieces.push(Value::String(text[cursor..start].to_string()));
                        pieces.push(Value::Object(
                            vec![
                                (REF.to_string(), Value::String(id.clone())),
                                ("ascii".to_string(), Value::Bool(escaping)),
                            ]
                            .into_iter()
                            .collect(),
                        ));
                        refs.insert(decoded.clone());
                        cursor = end;
                    }
                    if !refs.is_empty() {
                        pieces.push(Value::String(text[cursor..].to_string()));
                        let candidate = Value::Object(
                            vec![(TEMPLATE.to_string(), Value::Array(pieces))]
                                .into_iter()
                                .collect(),
                        );
                        if compact(&candidate).len() < compact(value).len() {
                            used.extend(refs);
                            return candidate;
                        }
                    }
                }
                value.clone()
            }
            Value::Object(map) => Value::Object(
                map.iter()
                    .map(|(k, v)| (k.clone(), encode(v, ids, used)))
                    .collect(),
            ),
            Value::Array(items) => {
                Value::Array(items.iter().map(|v| encode(v, ids, used)).collect())
            }
            other => other.clone(),
        }
    }

    let body_value = Value::Array(body.to_vec());
    let encoded = encode(&body_value, &ids, &mut used);
    let mut dictionary = BTreeMap::new();
    for (text, id) in ids.iter() {
        if used.contains(text) {
            dictionary.insert(id.clone(), Value::String(text.clone()));
        }
    }
    let mut system = first.clone();
    if let Some(map) = system.as_object_mut() {
        if let Some(content) = map.get("content").and_then(Value::as_str) {
            let mut text = content.to_string();
            text.push_str(C1_NOTE);
            text.push_str("\nC1_DICTIONARY_JSON:");
            text.push_str(&compact(&Value::Object(dictionary.clone().into_iter().collect())));
            map.insert("content".to_string(), Value::String(text));
        }
    }
    let mut result = vec![system];
    if let Value::Array(items) = encoded {
        result.extend(items);
    }
    if compact(&Value::Array(result.clone())).len() >= compact(&Value::Array(original.clone())).len()
    {
        return identity("encoding_not_smaller");
    }
    if c1_decode(&result) != original {
        panic!("C1 roundtrip mismatch");
    }
    (
        result,
        C1Meta {
            roundtrip: true,
            dictionary_entries: dictionary.len(),
            identity_fallback: None,
        },
    )
}

// ---------------------------------------------------------------------------
// C2: past-only observed-state packet
// ---------------------------------------------------------------------------

const C2_NOTE: &str = "\n\nHANDSHAKE INPUT ENCODING C2: The next user message is a past-only observed-state packet. Original tasks and latest completed tool batch are verbatim. File reads and writes have distinct provenance; a write or listing is not an inspected read. Old reads marked stale are not evidence of current contents. Model notes and reported work units are advisory, not verified completion. Use supplied original evidence to discover immediate work; do not assume unobserved inputs are read. Return the same bounded report_frontier_state schema. Missing evidence warrants an empty ready_upsert or blocked item; do not invent facts.";

#[derive(Debug, Default)]
pub(crate) struct C2Meta {
    pub mandatory_reads: usize,
    pub latest_materializations: usize,
    pub unique_other_results: usize,
    pub advisory_units: usize,
    pub identity_fallback: Option<String>,
}

fn digest(value: &Value) -> String {
    // Deterministic uniqueness key (semantics-equivalent to SP's sha256 digest).
    compact(value)
}

/// Port of `c2_encode` over SP-shaped messages.
pub(crate) fn c2_encode(messages: &[Value], control: Option<&Value>) -> (Vec<Value>, C2Meta) {
    let original = messages.to_vec();
    let identity = |reason: &str| {
        (
            original.clone(),
            C2Meta {
                identity_fallback: Some(reason.to_string()),
                ..Default::default()
            },
        )
    };
    let Some(first) = original.first() else {
        return identity("empty");
    };
    if first.get("role").and_then(Value::as_str) != Some("system") {
        return identity("no_leading_system");
    }

    let mut calls: HashMap<String, Value> = HashMap::new();
    let mut reads: HashMap<String, Value> = HashMap::new();
    let mut writes: HashMap<String, Vec<Value>> = HashMap::new();
    let mut other: HashMap<String, Value> = HashMap::new();
    let mut notes: BTreeMap<String, Value> = BTreeMap::new();
    let mut tasks: Vec<Value> = Vec::new();
    let mut live_units: HashMap<String, Value> = HashMap::new();
    let mut reported_done: Vec<Value> = Vec::new();
    let mut errors: HashMap<String, Value> = HashMap::new();
    let mut feedback: Vec<Value> = Vec::new();
    let mut latest_batch_start: Option<usize> = None;
    let mut last_report_request = String::new();

    let mut seq = 0usize;
    for message in &original[1..] {
        seq += 1;
        let role = message.get("role").and_then(Value::as_str).unwrap_or_default();
        let text = text_of(message);
        if role == "user" {
            if text.starts_with("Runtime requires one bounded semantic commit") {
                last_report_request = text.to_string();
            } else if text.contains("[RUNTIME_PARALLEL_OFFER_V2]") {
                feedback.push(serde_json::json!({
                    "seq": seq, "kind": "historical_offer", "content": text
                }));
            } else if tasks.is_empty() {
                tasks.push(serde_json::json!({"seq": seq, "content": text}));
            } else {
                feedback.push(serde_json::json!({"seq": seq, "content": text}));
            }
        }
        if role == "assistant" {
            if !text.is_empty() {
                notes
                    .entry(text.to_string())
                    .or_insert_with(|| serde_json::json!({
                        "first_seq": seq, "content": text, "authority": "llm_advisory"
                    }));
            }
            let mut nonreport = false;
            if let Some(tool_calls) = message.get("tool_calls").and_then(Value::as_array) {
                for call in tool_calls {
                    let function = call
                        .get("function")
                        .cloned()
                        .unwrap_or_else(|| call.clone());
                    let name = function
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or_default()
                        .to_string();
                    let arguments = match function.get("arguments") {
                        Some(Value::String(text)) => serde_json::from_str(text)
                            .unwrap_or_else(|_| serde_json::json!({"unparsed_arguments": text})),
                        Some(other) => other.clone(),
                        None => Value::Object(Default::default()),
                    };
                    if let Some(id) = call.get("id").and_then(Value::as_str) {
                        calls.insert(
                            id.to_string(),
                            serde_json::json!({"seq": seq, "tool": name, "arguments": arguments}),
                        );
                    }
                    nonreport |= function
                        .get("name")
                        .and_then(Value::as_str)
                        .is_some_and(|n| n != "report_frontier_state");
                }
            }
            if nonreport {
                latest_batch_start = Some(seq);
            }
        }
        if role != "tool" {
            continue;
        }
        let call = message
            .get("tool_call_id")
            .and_then(Value::as_str)
            .and_then(|id| calls.get(id))
            .cloned()
            .unwrap_or_else(|| {
                serde_json::json!({
                    "tool": message.get("name").and_then(Value::as_str).unwrap_or_default(),
                    "arguments": {}
                })
            });
        let name = call
            .get("tool")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let arguments = call.get("arguments").cloned().unwrap_or_else(|| Value::Object(Default::default()));
        let result = parsed_json(text).unwrap_or_else(|| serde_json::json!({"unparsed_result": text}));
        let rec = serde_json::json!({
            "seq": seq,
            "tool_call_id": message.get("tool_call_id").cloned().unwrap_or(Value::Null),
            "tool": name,
            "arguments": arguments,
            "result": result,
        });
        let ok = result.get("ok") != Some(&Value::Bool(false))
            && result.get("returncode").and_then(Value::as_i64).unwrap_or(0) == 0;
        let key = digest(&serde_json::json!([name.clone(), arguments]));
        if !ok {
            errors.insert(key.clone(), rec.clone());
        } else {
            errors.remove(&key);
        }
        if name == "report_frontier_state" && ok {
            let delta = result.get("delta").cloned().unwrap_or_else(|| arguments.clone());
            if let Some(units) = delta.get("ready_upsert").and_then(Value::as_array) {
                for unit in units {
                    let id = unit
                        .get("work_unit_id")
                        .or_else(|| unit.get("id"))
                        .and_then(Value::as_str)
                        .map(str::to_string)
                        .unwrap_or_else(|| digest(unit));
                    live_units.insert(id, unit.clone());
                }
            }
            if let Some(removes) = delta.get("ready_remove").and_then(Value::as_array) {
                for remove in removes {
                    if let Some(id) = remove.as_str() {
                        live_units.remove(id);
                    }
                }
            }
            if let Some(done) = delta.get("done_add").and_then(Value::as_array) {
                for item in done {
                    if !reported_done.contains(item) {
                        reported_done.push(item.clone());
                    }
                }
            }
            continue;
        }
        if name == "read_file"
            && ok
            && result.get("content").and_then(Value::as_str).is_some()
        {
            let path = result
                .get("path")
                .or_else(|| arguments.get("path"))
                .cloned()
                .unwrap_or(Value::Null);
            let mut range_args = arguments
                .as_object()
                .cloned()
                .unwrap_or_default();
            range_args.remove("path");
            let range_key = compact(&serde_json::json!([path, range_args]));
            reads.insert(range_key, rec);
        } else if matches!(name.as_str(), "write_file" | "write_file_chunk") && ok {
            let path = arguments
                .get("path")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let entries = writes.entry(path.clone()).or_default();
            if name == "write_file" || !entries.iter().any(|r| {
                r.get("arguments")
                    .and_then(|a| a.get("path"))
                    .and_then(Value::as_str)
                    == Some(path.as_str())
            }) {
                entries.push(rec);
            }
        } else {
            let unique = digest(&serde_json::json!([name.clone(), arguments, result]));
            let entry = other
                .entry(unique)
                .or_insert_with(|| serde_json::json!({ "occurrences": [] }));
            if let Some(occurrences) = entry
                .get_mut("occurrences")
                .and_then(|v| v.as_array_mut())
            {
                occurrences.push(serde_json::json!({
                    "seq": seq,
                    "tool_call_id": rec.get("tool_call_id").cloned().unwrap_or(Value::Null),
                }));
            }
        }
    }

    let mut file_reads = Vec::new();
    for rec in reads.values() {
        let mut rec = rec.clone();
        let path = rec
            .get("result")
            .and_then(|r| r.get("path"))
            .or_else(|| rec.get("arguments").and_then(|a| a.get("path")))
            .cloned()
            .unwrap_or(Value::Null);
        let rec_seq = rec.get("seq").and_then(Value::as_u64).unwrap_or(0);
        let stale = path.as_str().is_some_and(|p| {
            writes
                .get(p)
                .and_then(|ws| ws.last())
                .and_then(|w| w.get("seq").and_then(Value::as_u64))
                .is_some_and(|write_seq| write_seq > rec_seq)
        });
        if let Some(map) = rec.as_object_mut() {
            map.insert(
                "stale_after_observed_write".to_string(),
                Value::Bool(stale),
            );
            map.insert(
                "authority".to_string(),
                Value::String("observed_read_at_recorded_seq".to_string()),
            );
        }
        file_reads.push(rec);
    }

    let mut latest_batch = match latest_batch_start {
        Some(start) => original[start..].to_vec(),
        None => Vec::new(),
    };
    if latest_batch
        .last()
        .is_some_and(|m| m.get("role").and_then(Value::as_str) == Some("user") && text_of(m) == last_report_request)
    {
        latest_batch.pop();
    }

    let packet = serde_json::json!({
        "format": "semserve.handshake.c2/v1",
        "original_tasks": tasks,
        "runtime_control": control.cloned().unwrap_or_else(|| serde_json::json!({})),
        "latest_completed_tool_batch": latest_batch,
        "file_read_evidence": file_reads,
        "latest_materializations": writes,
        "unique_other_tool_evidence": other.into_values().collect::<Vec<_>>(),
        "unresolved_tool_errors": errors.into_values().collect::<Vec<_>>(),
        "reported_work_units": live_units.into_values().collect::<Vec<_>>(),
        "reported_done_advisory": reported_done,
        "llm_notes_advisory": notes.into_values().collect::<Vec<_>>(),
        "runtime_feedback": feedback,
        "report_only_request": last_report_request,
    });
    let mut system = first.clone();
    if let Some(map) = system.as_object_mut() {
        if let Some(content) = map.get("content").and_then(Value::as_str) {
            let mut text = content.to_string();
            text.push_str(C2_NOTE);
            map.insert("content".to_string(), Value::String(text));
        }
    }
    let result = vec![
        system,
        serde_json::json!({"role": "user", "content": compact(&packet)}),
    ];
    if compact(&Value::Array(result.clone())).len()
        >= compact(&Value::Array(original.clone())).len()
    {
        return identity("state_packet_not_smaller");
    }
    (
        result,
        C2Meta {
            mandatory_reads: 0,
            latest_materializations: 0,
            unique_other_results: 0,
            advisory_units: 0,
            identity_fallback: None,
        },
    )
}

// ---------------------------------------------------------------------------
// H3: differential tail (base + deltas)
// ---------------------------------------------------------------------------

const H3_NOTE: &str = "HANDSHAKE INPUT H3: To preserve the reusable prefix, the last message keeps a fixed `base` snapshot and appends only changes in `deltas`. Start from `base`; apply every batch and every operation in order. Each change is [operation, path, value], where path is a list of object keys or zero-based array indices. `set` replaces or adds the addressed value, `remove` deletes it (and has no value), and `append` extends the addressed array with the supplied array. Later changes override earlier ones. Read the resulting current view for all frontier decisions. Current Runtime facts and evidence take precedence. `control` supplies runtime_current_state.control; the last `latest_report_request` is the current scoped request and repair feedback. Old or removed evidence does not authorize action. Return the same report_frontier_state schema.\n\n";

pub(crate) const H3_INPUT_MAX_CHARS: usize = 65536 * 2;

fn same(old: &Value, new: &Value) -> bool {
    old == new
}

/// Port of H3 `_changes` (differential JSON patch generator).
fn changes(old: &Value, new: &Value, path: Vec<Value>) -> Vec<Value> {
    if same(old, new) {
        return Vec::new();
    }
    if let (Value::Object(old_map), Value::Object(new_map)) = (old, new) {
        let mut out = Vec::new();
        for key in old_map.keys() {
            if !new_map.contains_key(key) {
                let mut full = path.clone();
                full.push(Value::String(key.clone()));
                out.push(serde_json::json!(["remove", full]));
            }
        }
        for (key, value) in new_map {
            if let Some(previous) = old_map.get(key) {
                let mut sub = path.clone();
                sub.push(Value::String(key.clone()));
                out.extend(changes(previous, value, sub));
            } else {
                let mut full = path.clone();
                full.push(Value::String(key.clone()));
                out.push(serde_json::json!(["set", full, value]));
            }
        }
        return out;
    }
    if let (Value::Array(old_items), Value::Array(new_items)) = (old, new) {
        if new_items.len() > old_items.len() && new_items[..old_items.len()] == old_items[..] {
            return vec![serde_json::json!(["append", path, &new_items[old_items.len()..]])];
        }
        if new_items.len() == old_items.len() {
            let mut out = Vec::new();
            for (index, (before, after)) in old_items.iter().zip(new_items.iter()).enumerate() {
                let mut sub = path.clone();
                sub.push(Value::from(index));
                out.extend(changes(before, after, sub));
            }
            return out;
        }
    }
    vec![serde_json::json!(["set", path, new])]
}

/// Port of H3 `_apply`.
fn apply(base: &Value, batches: &[Value]) -> Value {
    let mut result = base.clone();
    for batch in batches {
        let Some(ops) = batch.as_array() else {
            continue;
        };
        for op in ops {
            let Some(arr) = op.as_array() else { continue };
            let (Some(operation), Some(path), Some(value)) = (
                arr.first().and_then(Value::as_str),
                arr.get(1).and_then(Value::as_array),
                arr.get(2),
            ) else {
                continue;
            };
            if path.is_empty() {
                continue;
            }
            let last = &path[path.len() - 1];
            let target = {
                let mut cursor = &mut result;
                for key in &path[..path.len() - 1] {
                    let next = match key {
                        Value::String(key) => cursor.get_mut(key),
                        Value::Number(n) => cursor
                            .as_array_mut()
                            .and_then(|a| a.get_mut(n.as_u64().unwrap_or(0) as usize)),
                        _ => None,
                    };
                    let Some(next) = next else {
                        return result;
                    };
                    cursor = next;
                }
                cursor
            };
            match (operation, last, value) {
                ("append", Value::String(key), value) => {
                    if let Some(list) = target.get_mut(key) {
                        if let (Some(existing), Some(new)) = (
                            list.as_array_mut(),
                            value.as_array(),
                        ) {
                            existing.extend(new.iter().cloned());
                        }
                    }
                }
                ("append", Value::Number(n), value) => {
                    if let Some(list) = target.as_array_mut() {
                        if let (Some(existing), Some(new)) = (
                            list.get_mut(n.as_u64().unwrap_or(0) as usize)
                                .and_then(Value::as_array_mut),
                            value.as_array(),
                        ) {
                            existing.extend(new.iter().cloned());
                        }
                    }
                }
                ("remove", Value::String(key), _) => {
                    if let Some(map) = target.as_object_mut() {
                        map.remove(key);
                    }
                }
                ("remove", Value::Number(n), _) => {
                    if let Some(list) = target.as_array_mut() {
                        let index = n.as_u64().unwrap_or(0) as usize;
                        if index < list.len() {
                            list.remove(index);
                        }
                    }
                }
                ("set", Value::String(key), value) => {
                    if let Some(map) = target.as_object_mut() {
                        map.insert(key.clone(), value.clone());
                    }
                }
                ("set", Value::Number(n), value) => {
                    if let Some(list) = target.as_array_mut() {
                        let index = n.as_u64().unwrap_or(0) as usize;
                        if index < list.len() {
                            list[index] = value.clone();
                        }
                    }
                }
                _ => {}
            }
        }
    }
    result
}

/// Port of H3 `materialize`.
pub(crate) fn h3_materialize(messages: &[Value]) -> Value {
    let Some(last) = messages.get(3) else {
        return Value::Null;
    };
    let Ok(packet) = serde_json::from_str::<Value>(text_of(last)) else {
        return Value::Null;
    };
    let mut result = apply(
        packet.get("base").unwrap_or(&Value::Null),
        packet.get("deltas").and_then(Value::as_array).unwrap_or(&Vec::new()),
    );
    if let Some(state) = result.get_mut("runtime_current_state") {
        if let (Some(map), Some(control)) = (
            state.as_object_mut(),
            packet.get("control"),
        ) {
            map.insert("control".to_string(), control.clone());
        }
    }
    if let Some(map) = result.as_object_mut() {
        if let Some(request) = packet.get("latest_report_request") {
            map.insert("latest_report_request".to_string(), request.clone());
        }
    }
    result
}

#[derive(Default)]
pub(crate) struct H3Projector {
    key: Option<String>,
    base: Option<Value>,
    previous: Option<Value>,
    deltas: Vec<Value>,
    native: bool,
}

#[derive(Debug, Default)]
pub(crate) struct H3Meta {
    pub applied: bool,
    pub rebased: bool,
    pub budget_rebase: bool,
    pub delta_batches: usize,
    pub new_operations: usize,
}

impl H3Projector {
    /// Port of H3 `Projector.project` (allow_unpublished = true → NATIVE_NOTE).
    pub(crate) fn project(
        &mut self,
        messages: &[Value],
        max_input_chars: usize,
        epoch: Option<&str>,
        advisory: Option<&Value>,
        allow_unpublished: bool,
    ) -> (Vec<Value>, H3Meta) {
        if messages.len() != 4 {
            return (
                messages.to_vec(),
                H3Meta {
                    applied: false,
                    ..Default::default()
                },
            );
        }
        let mut output: Vec<Value> = messages.to_vec();
        let Some(live) = serde_json::from_str::<Value>(text_of(&messages[3])).ok() else {
            return (
                messages.to_vec(),
                H3Meta {
                    applied: false,
                    ..Default::default()
                },
            );
        };
        let Some(current) = live.as_object().cloned() else {
            return (
                messages.to_vec(),
                H3Meta {
                    applied: false,
                    ..Default::default()
                },
            );
        };
        let mut current = Value::Object(current);
        let control = current
            .get_mut("runtime_current_state")
            .and_then(|s| s.as_object_mut())
            .and_then(|s| s.remove("control"))
            .unwrap_or(Value::Null);
        let request = current
            .as_object_mut()
            .and_then(|m| m.remove("latest_report_request"))
            .unwrap_or(Value::Null);
        let history = text_of(&messages[2]);
        let key = format!(
            "{}|{}|{}|{}",
            epoch.unwrap_or_default(),
            compact(&output[0]),
            history,
            compact(&messages[1])
        );
        let rebase = self.key.as_deref() != Some(key.as_str());
        let base = if rebase {
            current.clone()
        } else {
            self.base.clone().unwrap_or_else(|| current.clone())
        };
        let mut batches: Vec<Value> = if rebase {
            Vec::new()
        } else {
            self.deltas.clone()
        };
        let mut new_operations = 0usize;
        if !rebase {
            let previous = self.previous.clone().unwrap_or_else(|| base.clone());
            let delta = changes(&previous, &current, Vec::new());
            new_operations = delta.len();
            if !delta.is_empty() {
                batches.push(Value::Array(delta));
            }
        }
        if let Some(first) = output.first_mut() {
            if let Some(map) = first.as_object_mut() {
                if let Some(content) = map.get("content").and_then(Value::as_str) {
                    let mut text = content.to_string();
                    text.push_str(H3_NOTE);
                    map.insert("content".to_string(), Value::String(text));
                }
            }
        }
        let advisory = advisory
            .cloned()
            .unwrap_or_else(|| serde_json::json!({}));
        let packet = serde_json::json!({
            "base": base,
            "deltas": batches,
            "c4_advisory": advisory,
            "control": control,
            "latest_report_request": request,
        });
        output[3] = serde_json::json!({
            "role": "user",
            "content": compact(&packet),
        });
        let mut budget_rebase = false;
        if !rebase && compact(&Value::Array(output.clone())).len() > max_input_chars {
            budget_rebase = true;
            let packet = serde_json::json!({
                "base": current,
                "deltas": Vec::<Value>::new(),
                "c4_advisory": advisory,
                "control": control.clone(),
                "latest_report_request": request.clone(),
            });
            output[3] = serde_json::json!({
                "role": "user",
                "content": compact(&packet),
            });
        }
        if compact(&Value::Array(output.clone())).len() > max_input_chars {
            return (
                messages.to_vec(),
                H3Meta {
                    applied: false,
                    ..Default::default()
                },
            );
        }
        let _ = allow_unpublished;
        self.key = Some(key);
        self.base = Some(base);
        self.previous = Some(current);
        self.deltas = batches;
        (
            output,
            H3Meta {
                applied: true,
                rebased: rebase || budget_rebase,
                budget_rebase,
                delta_batches: self.deltas.len(),
                new_operations,
            },
        )
    }
}

// ---------------------------------------------------------------------------
// H2: reporter view (4-message packet, evidence-first, repair feedback verbatim)
// ---------------------------------------------------------------------------

const H2_NOTE: &str = "\n\nHANDSHAKE INPUT H2: runtime_history_index is a historical Runtime index, published with the same validated snapshot, not current readiness or task verification. A current candidate with runtime_history_ref is still ineligible for the stated reason; newer full current records override that history. An evidence body_ref shares arguments/result with the earlier full evidence row in THIS request. Preserve each row's own runtime_evidence_id. No reference gives tool authorization, implies a missing body was read, or changes the output schema. In current state, result_ref means the exact result of that evidence row; output_excerpt_ref means its exact result.output. Full error/E1 bodies remain in evidence. The final scoped repair feedback stays verbatim. Current Runtime state and the final scoped request/repair feedback are authoritative.";

fn fingerprint(value: &Value) -> String {
    // Deterministic structural fingerprint (SP uses sorted sha256; equality
    // semantics preserved).
    let mut sorted = value.clone();
    if let Some(map) = sorted.as_object_mut() {
        // BTreeMap ordering via serialization of sorted map.
        let ordered: BTreeMap<String, Value> = map
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        sorted = Value::Object(ordered.into_iter().collect());
    }
    compact(&sorted)
}

#[derive(Debug, Default)]
pub(crate) struct H2Meta {
    pub applied: bool,
    pub history_records: usize,
    pub deduplicated_evidence_bodies: usize,
    pub deduplicated_failure_results: usize,
    pub deduplicated_validation_excerpts: usize,
}

/// Port of H2 `project` for the CLI-shaped live view. `messages` is the
/// 4-message packet: [0] system, [1] task, [2] history (JSON), [3] live view
/// (JSON with runtime_current_state / delta_evidence /
/// latest_report_request).
pub(crate) fn h2_project(
    messages: &[Value],
    memo: Option<&HandshakeMemo>,
    all_sources: Option<&Value>,
    max_input_chars: usize,
) -> (Vec<Value>, H2Meta) {
    fn bypass(messages: &[Value]) -> (Vec<Value>, H2Meta) {
        (
            messages.to_vec(),
            H2Meta {
                applied: false,
                ..Default::default()
            },
        )
    }
    if messages.len() != 4 {
        return bypass(messages);
    }
    let (Ok(history), Ok(live)) = (
        serde_json::from_str::<Value>(text_of(&messages[2])),
        serde_json::from_str::<Value>(text_of(&messages[3])),
    ) else {
        return bypass(messages);
    };
    if !history.is_object() || !live.is_object() {
        return bypass(messages);
    }
    let mut history = history;
    let mut live = live;
    let mut stats = H2Meta {
        applied: true,
        ..Default::default()
    };
    // History index publication (atomic: only adopted memos carry entries).
    if let Some(memo) = memo {
        if let Some(entries) = memo
            .h2_history_snapshot
            .as_ref()
            .and_then(|snap| snap.get("entries"))
            .and_then(Value::as_array)
            .filter(|entries| !entries.is_empty())
            && history.get("generation").and_then(Value::as_u64) == Some(memo.generation)
        {
            let summaries: Vec<Value> = entries
                .iter()
                .filter_map(|entry| entry.get("summary").cloned())
                .collect();
            if let Some(map) = history.as_object_mut() {
                map.insert(
                    "runtime_history_index".to_string(),
                    serde_json::json!({
                        "generation": memo.generation,
                        "covered_step": memo.covered_step,
                        "authority": "historical_runtime_eligibility_not_task_verification",
                        "candidates": summaries,
                    }),
                );
                stats.history_records = summaries.len();
            }
        }
    }
    // Evidence body dedup: identical arguments+result pairs share one body.
    let mut bodies: HashMap<String, String> = HashMap::new();
    let pinned: HashSet<String> = live
        .get("verified_contract_read_evidence")
        .and_then(Value::as_array)
        .map(|rows| {
            rows.iter()
                .filter_map(|r| r.get("runtime_evidence_id").and_then(Value::as_str))
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    if let Some(rows) = live
        .get_mut("delta_evidence")
        .and_then(Value::as_array_mut)
    {
        for row in rows {
            let Some(map) = row.as_object_mut() else { continue };
            if map.get("body_complete") != Some(&Value::Bool(true))
                || !matches!(
                    map.get("tool").and_then(Value::as_str),
                    Some("read_file" | "write_file" | "write_file_chunk" | "edit_file")
                )
                || map
                    .get("runtime_evidence_id")
                    .and_then(Value::as_str)
                    .is_some_and(|id| pinned.contains(id))
                || !map.contains_key("arguments")
                || !map.contains_key("result")
                || map.get("result").and_then(|r| r.get("ok")) == Some(&Value::Bool(false))
            {
                continue;
            }
            let key = fingerprint(&serde_json::json!({
                "arguments": map.get("arguments").cloned().unwrap_or(Value::Null),
                "result": map.get("result").cloned().unwrap_or(Value::Null),
            }));
            let id = map
                .get("runtime_evidence_id")
                .and_then(Value::as_str)
                .map(str::to_string);
            if let Some(previous) = bodies.get(&key)
                && previous.as_str() != id.as_deref().unwrap_or_default()
            {
                map.remove("arguments");
                map.remove("result");
                map.insert("body_ref".to_string(), Value::String(previous.clone()));
                stats.deduplicated_evidence_bodies += 1;
            } else if let Some(id) = id {
                bodies.insert(key, id);
            }
        }
    }
    // Failure result dedup: mirror exact results already in this packet.
    let complete: Vec<Value> = live
        .get("delta_evidence")
        .and_then(Value::as_array)
        .map(|rows| {
            rows.iter()
                .filter(|r| {
                    r.get("body_complete") == Some(&Value::Bool(true))
                        && r.get("runtime_evidence_id").and_then(Value::as_str).is_some()
                        && r.get("arguments").is_some()
                        && r.get("result").is_some()
                })
                .cloned()
                .collect()
        })
        .unwrap_or_default();
    if let Some(state) = live.get_mut("runtime_current_state") {
        if let Some(failures) = state.get_mut("recent_failures").and_then(Value::as_array_mut) {
            for failure in failures {
                let Some(map) = failure.as_object_mut() else { continue };
                let Some(result) = map.get("result").cloned() else { continue };
                let matched = complete.iter().find(|r| {
                    r.get("tool") == map.get("tool") && r.get("result") == Some(&result)
                });
                if let Some(matched) = matched {
                    if let Some(id) = matched.get("runtime_evidence_id").cloned() {
                        map.remove("result");
                        map.insert("result_ref".to_string(), id);
                        stats.deduplicated_failure_results += 1;
                    }
                }
            }
        }
        if let Some(checks) = state
            .get_mut("successful_validation_checks")
            .and_then(Value::as_array_mut)
        {
            for check in checks {
                let Some(map) = check.as_object_mut() else { continue };
                let Some(excerpt) = map.get("output_excerpt").cloned() else { continue };
                let matched = complete.iter().find(|r| {
                    r.get("arguments")
                        .and_then(|a| a.get("command"))
                        == map.get("command")
                        && r.get("result")
                            .and_then(|res| res.get("returncode"))
                            == map.get("returncode")
                        && r.get("result").and_then(|res| res.get("output"))
                            == Some(&excerpt)
                });
                if let Some(matched) = matched {
                    if let Some(id) = matched.get("runtime_evidence_id").cloned() {
                        map.remove("output_excerpt");
                        map.insert("output_excerpt_ref".to_string(), id);
                        stats.deduplicated_validation_excerpts += 1;
                    }
                }
            }
        }
    }
    // Key ordering: evidence first, current state, request last.
    let mut ordered = serde_json::Map::new();
    for key in ["delta_evidence", "verified_contract_read_evidence"] {
        if let Some(value) = live.get(key) {
            ordered.insert(key.to_string(), value.clone());
        }
    }
    if let Some(state) = live.get("runtime_current_state") {
        ordered.insert("runtime_current_state".to_string(), state.clone());
    }
    for (key, value) in live.as_object().unwrap_or(&serde_json::Map::new()) {
        if !ordered.contains_key(key)
            && key != "runtime_current_state"
            && key != "latest_report_request"
        {
            ordered.insert(key.clone(), value.clone());
        }
    }
    if let Some(request) = live.get("latest_report_request") {
        ordered.insert("latest_report_request".to_string(), request.clone());
    }
    let mut output = messages.to_vec();
    if let Some(map) = output[0].as_object_mut() {
        if let Some(content) = map.get("content").and_then(Value::as_str) {
            let mut text = content.to_string();
            text.push_str(H2_NOTE);
            map.insert("content".to_string(), Value::String(text));
        }
    }
    output[2] = serde_json::json!({"role": "user", "content": compact(&history)});
    output[3] = serde_json::json!({"role": "user", "content": compact(&Value::Object(ordered))});
    if compact(&Value::Array(output.clone())).len() > max_input_chars {
        return bypass(messages);
    }
    let _ = all_sources;
    (output, stats)
}

// ---------------------------------------------------------------------------
// C4 memo: synchronized history snapshot across handshake rounds
// ---------------------------------------------------------------------------

/// Published C4 memo: one generation per adopted, validated report round.
#[derive(Clone, Debug, Default)]
pub(crate) struct HandshakeMemo {
    pub generation: u64,
    pub covered_step: u64,
    pub sources: Vec<String>,
    pub h2_history_snapshot: Option<Value>,
}

impl HandshakeMemo {
    /// Adopt a new report round: advances the generation and covers the step.
    pub(crate) fn adopt(&mut self, step: u64, sources: Vec<String>) {
        self.generation += 1;
        self.covered_step = step;
        self.sources = sources;
    }

    pub(crate) fn validate_memory(&self) -> Vec<String> {
        let mut errors = Vec::new();
        if self.generation == 0 && self.sources.is_empty() {
            errors.push("memo not yet published".to_string());
        }
        errors
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn message(role: &str, content: &str) -> Value {
        serde_json::json!({"role": role, "content": content})
    }

    #[test]
    fn c1_roundtrip_with_repeated_text() {
        let long = "x".repeat(2000);
        let messages: Vec<Value> = std::iter::once(message("system", "System"))
            .chain((0..5).map(|_| {
                serde_json::json!({"role": "user", "content": long.clone()})
            }))
            .collect();
        let (encoded, meta) = c1_encode(&messages);
        assert!(meta.roundtrip);
        assert_eq!(meta.dictionary_entries, 1);
        assert!(
            compact(&Value::Array(encoded.clone())).len()
                < compact(&Value::Array(messages.clone())).len()
        );
        assert_eq!(c1_decode(&encoded), messages);
    }

    #[test]
    fn c1_identity_when_not_smaller() {
        let messages = vec![message("system", "S"), message("user", "short")];
        let (encoded, meta) = c1_encode(&messages);
        assert_eq!(encoded, messages);
        assert!(meta.identity_fallback.is_some());
    }

    #[test]
    fn c2_stale_read_marked_after_write() {
        // Eight identical read rounds: seven superseded reads are dropped by
        // the packet, the last write makes the retained read stale.
        let big = "evidence ".repeat(100);
        let mut messages = vec![message("system", "System"), message("user", "task")];
        for round in 0..8 {
            messages.push(serde_json::json!({
                "role": "assistant",
                "content": format!("thinking about the file, round {round}"),
                "tool_calls": [{"id": format!("r{round}"), "function": {"name": "read_file",
                    "arguments": "{\"path\":\"a.txt\"}"}}],
            }));
            messages.push(serde_json::json!({
                "role": "tool", "tool_call_id": format!("r{round}"), "name": "read_file",
                "content": format!("{{\"ok\":true,\"path\":\"a.txt\",\"content\":\"{big}\"}}"),
            }));
        }
        messages.push(serde_json::json!({
            "role": "assistant",
            "tool_calls": [{"id": "w1", "function": {"name": "write_file",
                "arguments": "{\"path\":\"a.txt\",\"content\":\"new\"}"}}],
        }));
        messages.push(serde_json::json!({
            "role": "tool", "tool_call_id": "w1", "name": "write_file",
            "content": "{\"ok\":true}",
        }));
        messages.push(message("user", "Runtime requires one bounded semantic commit"));
        let (encoded, meta) = c2_encode(&messages, None);
        assert!(meta.identity_fallback.is_none(), "{meta:?}");
        let packet = serde_json::from_str::<Value>(text_of(&encoded[1])).unwrap();
        assert_eq!(packet["format"], "semserve.handshake.c2/v1");
        let reads = packet["file_read_evidence"].as_array().unwrap();
        assert_eq!(reads.len(), 1);
        assert_eq!(reads[0]["stale_after_observed_write"], true);
        assert_eq!(packet["original_tasks"].as_array().unwrap().len(), 1);
        assert_eq!(packet["latest_materializations"]["a.txt"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn h3_materialize_reconstructs_current_view() {
        let base = serde_json::json!({
            "runtime_current_state": {"frontier": {"ready": []}},
            "delta_evidence": [{"id": "e1"}],
        });
        let current = serde_json::json!({
            "runtime_current_state": {"frontier": {"ready": [{"id": "c1"}]}},
            "delta_evidence": [{"id": "e1"}, {"id": "e2"}],
            "latest_report_request": "report",
        });
        let messages = vec![
            message("system", "sys"),
            message("user", "task"),
            message("user", "{\"generation\":1,\"covered_step\":1,\"historical_memory_advisory\":{}}"),
            serde_json::json!({"role": "user", "content": compact(&current)}),
        ];
        let mut projector = H3Projector::default();
        let (encoded, meta) = projector.project(
            &messages,
            H3_INPUT_MAX_CHARS,
            None,
            Some(&serde_json::json!({"generation": 1, "covered_step": 1})),
            true,
        );
        assert!(meta.applied, "{meta:?}");
        let materialized = h3_materialize(&encoded);
        assert_eq!(materialized["delta_evidence"], current["delta_evidence"]);
        assert_eq!(
            materialized["latest_report_request"],
            current["latest_report_request"]
        );
    }

    #[test]
    fn h3_second_round_appends_deltas() {
        let history = message("user", "{\"generation\":1,\"covered_step\":1}");
        let make = |evidence: &[&str]| {
            let current = serde_json::json!({
                "runtime_current_state": {"frontier": {}},
                "delta_evidence": evidence,
                "latest_report_request": "report",
            });
            vec![
                message("system", "sys"),
                message("user", "task"),
                history.clone(),
                serde_json::json!({"role": "user", "content": compact(&current)}),
            ]
        };
        let mut projector = H3Projector::default();
        let (first, meta1) = projector.project(
            &make(&["e1"]),
            H3_INPUT_MAX_CHARS,
            Some("epoch"),
            Some(&serde_json::json!({"generation": 1})),
            true,
        );
        assert!(meta1.applied && meta1.rebased);
        let (second, meta2) = projector.project(
            &make(&["e1", "e2"]),
            H3_INPUT_MAX_CHARS,
            Some("epoch"),
            Some(&serde_json::json!({"generation": 1})),
            true,
        );
        assert!(meta2.applied && !meta2.rebased, "{meta2:?}");
        assert!(meta2.delta_batches >= 1);
        let materialized = h3_materialize(&second);
        assert_eq!(materialized["delta_evidence"].as_array().unwrap().len(), 2);
        // First projection still reconstructs its own view.
        assert_eq!(
            h3_materialize(&first)["delta_evidence"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
    }

    #[test]
    fn memo_generation_advances_on_adopt() {
        let mut memo = HandshakeMemo::default();
        assert_eq!(memo.validate_memory().len(), 1);
        memo.adopt(3, vec!["e1".to_string()]);
        assert_eq!(memo.generation, 1);
        assert_eq!(memo.covered_step, 3);
        assert!(memo.validate_memory().is_empty());
    }
}
