//! File-update engine reconstructed for the published source release.
//!
//! The original module was omitted from the `Publish Codex CLI 0.164.0`
//! source drop; this reconstruction restores the API surface consumed by
//! `lib.rs`, `invocation.rs`, and `core::turn_diff_tracker` with semantics
//! pinned by `file_update_tests.rs` and the `apply-patch/tests/suite` tests:
//! chunk matching (exact -> rstrip -> trim -> unicode-normalized, via
//! `seek_sequence`), EOF anchoring, sequential replacement application, and
//! chunk-boundary-preserving unified diffs.

use codex_exec_server::ExecutorFileSystem;
use codex_exec_server::FileSystemSandboxContext;
use codex_exec_server::ReadFileOptions;
use codex_utils_path_uri::PathUri;

use crate::ApplyPatchError;
use crate::parser::UpdateFileChunk;
use crate::seek_sequence::seek_sequence;

/// Original and post-chunk file contents.
#[derive(Clone, Debug, PartialEq)]
pub struct AppliedPatch {
    pub original_contents: String,
    pub new_contents: String,
}

/// One verified file update: unified diff plus original and new contents.
#[derive(Clone, Debug, PartialEq)]
pub struct ApplyPatchFileUpdate {
    pub unified_diff: String,
    pub original_content: String,
    pub content: String,
}

fn split_lines(contents: &str) -> Vec<String> {
    contents
        .split('\n')
        .map(|line| line.strip_suffix('\r').unwrap_or(line).to_string())
        .collect()
}

fn join_lines(lines: &[String], original: &str) -> String {
    let ending = if original.contains("\r\n") { "\r\n" } else { "\n" };
    let mut joined = lines.join(ending);
    if original.ends_with('\n') && !joined.ends_with('\n') {
        joined.push_str(ending);
    }
    joined
}

/// Matches every chunk against the (evolving) file and returns the final
/// lines plus, for each chunk, its (start, end) span in ORIGINAL line space.
fn compute_replacements(
    original_lines: &[String],
    chunks: &[UpdateFileChunk],
) -> Result<(Vec<String>, Vec<(usize, usize, Vec<String>)>), ApplyPatchError> {
    let mut lines: Vec<String> = original_lines.to_vec();
    let mut applied: Vec<(usize, usize, Vec<String>)> = Vec::new();
    let mut offset: isize = 0;
    for chunk in chunks {
        let context_idx = match &chunk.change_context {
            Some(context) => {
                let index = seek_sequence(&lines, &[context.clone()], 0, false).ok_or_else(|| {
                    ApplyPatchError::ComputeReplacements(format!(
                        "change context line not found: {context}"
                    ))
                })?;
                index + 1
            }
            None => 0,
        };
        let start = if chunk.old_lines.is_empty() {
            // Pure addition: after the change context, or at end-of-file.
            if chunk.change_context.is_some() {
                context_idx
            } else {
                lines.len()
            }
        } else {
            seek_sequence(
                &lines,
                &chunk.old_lines,
                context_idx,
                chunk.is_end_of_file,
            )
            .ok_or_else(|| {
                ApplyPatchError::ComputeReplacements(
                    "chunk did not match file contents".to_string(),
                )
            })?
        };
        let end = start + chunk.old_lines.len();
        let original_start = (start as isize + offset).max(0) as usize;
        offset += chunk.new_lines.len() as isize - chunk.old_lines.len() as isize;
        let mut next = Vec::with_capacity(lines.len() - chunk.old_lines.len() + chunk.new_lines.len());
        next.extend_from_slice(&lines[..start]);
        next.extend_from_slice(&chunk.new_lines);
        next.extend_from_slice(&lines[end..]);
        lines = next;
        applied.push((original_start, original_start + chunk.old_lines.len(), chunk.new_lines.clone()));
    }
    Ok((lines, applied))
}

/// Renders a unified diff preserving the chunk boundaries (context lines
/// inside a chunk render as context; headers count only chunk lines).
fn render_unified_diff(chunks: &[UpdateFileChunk], applied: &[(usize, usize, Vec<String>)]) -> String {
    let mut out = String::new();
    for ((start, end, _), chunk) in applied.iter().zip(chunks.iter()) {
        let old_count = end - start;
        let new_count = chunk.new_lines.len();
        out.push_str(&format!(
            "@@ -{},{} +{},{} @@\n",
            start + 1,
            old_count,
            start + 1,
            new_count
        ));
        let max = chunk.old_lines.len().max(chunk.new_lines.len());
        for k in 0..max {
            let old_line = chunk.old_lines.get(k);
            let new_line = chunk.new_lines.get(k);
            match (old_line, new_line) {
                (Some(old), Some(new)) if old == new => {
                    out.push(' ');
                    out.push_str(old);
                    out.push('\n');
                }
                (old, new) => {
                    if let Some(old) = old {
                        out.push('-');
                        out.push_str(old);
                        out.push('\n');
                    }
                    if let Some(new) = new {
                        out.push('+');
                        out.push_str(new);
                        out.push('\n');
                    }
                }
            }
        }
    }
    out
}

/// Computes the post-chunk contents for one file without touching disk writes.
pub async fn derive_new_contents_from_chunks(
    path: &PathUri,
    chunks: &[UpdateFileChunk],
    fs: &dyn ExecutorFileSystem,
    follow_symlinks: bool,
    sandbox: Option<&FileSystemSandboxContext>,
) -> Result<AppliedPatch, ApplyPatchError> {
    let original_contents = fs
        .read_file_text(path, ReadFileOptions { follow_symlinks }, sandbox)
        .await?;
    let original_lines = split_lines(&original_contents);
    let (new_lines, _) = compute_replacements(&original_lines, chunks)?;
    let new_contents = join_lines(&new_lines, &original_contents);
    Ok(AppliedPatch {
        original_contents,
        new_contents,
    })
}

/// Reads the file, applies `chunks`, and produces the unified diff with no
/// extra context lines around each hunk.
pub async fn unified_diff_from_chunks(
    path: &PathUri,
    chunks: &[UpdateFileChunk],
    fs: &dyn ExecutorFileSystem,
    sandbox: Option<&FileSystemSandboxContext>,
) -> Result<ApplyPatchFileUpdate, ApplyPatchError> {
    unified_diff_from_chunks_with_context(path, chunks, fs, sandbox, /*context_lines*/ 0).await
}

/// Same as [`unified_diff_from_chunks`], accepting a context-line count for
/// API compatibility (chunk boundaries already carry their own context).
pub async fn unified_diff_from_chunks_with_context(
    path: &PathUri,
    chunks: &[UpdateFileChunk],
    fs: &dyn ExecutorFileSystem,
    sandbox: Option<&FileSystemSandboxContext>,
    _context_lines: usize,
) -> Result<ApplyPatchFileUpdate, ApplyPatchError> {
    let original_content = fs
        .read_file_text(path, ReadFileOptions::default(), sandbox)
        .await?;
    let original_lines = split_lines(&original_content);
    let (new_lines, applied) = compute_replacements(&original_lines, chunks)?;
    let content = join_lines(&new_lines, &original_content);
    let unified_diff = render_unified_diff(chunks, &applied);
    Ok(ApplyPatchFileUpdate {
        unified_diff,
        original_content,
        content,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chunk(old: &[&str], new: &[&str], context: Option<&str>, eof: bool) -> UpdateFileChunk {
        UpdateFileChunk {
            change_context: context.map(str::to_owned),
            old_lines: old.iter().map(|s| s.to_string()).collect(),
            new_lines: new.iter().map(|s| s.to_string()).collect(),
            context_line_indices: Vec::new(),
            is_end_of_file: eof,
        }
    }

    #[test]
    fn sequential_chunk_application_matches_tests() {
        let original = ["line1", "line2", "line3"].map(str::to_owned).to_vec();
        let chunks = vec![
            chunk(&[], &["after-context", "second-line"], None, false),
            chunk(&["line1", "line2", "line3"], &["line1", "line2-replacement"], None, false),
        ];
        let (lines, applied) = compute_replacements(&original, &chunks).unwrap();
        assert_eq!(lines, ["line1", "line2-replacement", "after-context", "second-line"]);
        assert_eq!(applied.len(), 2);
        // First chunk (pure addition) anchored at EOF of the original.
        assert_eq!(applied[0].0, 3);
    }

    #[test]
    fn eof_anchored_chunk_appends() {
        let original = ["a", "b", "c", "d", "e", "f"].map(str::to_owned).to_vec();
        let chunks = vec![
            chunk(&["a", "b"], &["a", "B"], None, false),
            chunk(&["c", "d", "e"], &["c", "d", "E"], None, false),
            chunk(&["f"], &["f", "g"], None, true),
        ];
        let (lines, _) = compute_replacements(&original, &chunks).unwrap();
        assert_eq!(lines, ["a", "B", "c", "d", "E", "f", "g"]);
    }

    #[test]
    fn unified_diff_respects_chunk_boundaries() {
        let original = "foo\nbar\nbaz\nqux\n";
        let chunks = vec![
            chunk(&["foo", "bar"], &["foo", "BAR"], None, false),
            chunk(&["baz", "qux"], &["baz", "QUX"], None, false),
        ];
        let (new_lines, applied) =
            compute_replacements(&split_lines(original), &chunks).unwrap();
        assert_eq!(join_lines(&new_lines, original), "foo\nBAR\nbaz\nQUX\n");
        let diff = render_unified_diff(&chunks, &applied);
        let expected = "@@ -1,4 +1,4 @@\n foo\n-bar\n+BAR\n baz\n-qux\n+QUX\n";
        assert_eq!(diff, expected);
    }
}
