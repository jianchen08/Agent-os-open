//! 会话输出缓冲与模型输出截断。
//!
//! 缓冲上限照 Codex 常量（1 MiB，尾部保留）；截断按 token 预算
//! （1 token ≈ 4 字节），保留头尾、中间以标记省略，并回报原始 token 数。

use std::collections::VecDeque;

pub const MAX_OUTPUT_BYTES: usize = 1024 * 1024;
pub const DEFAULT_MAX_OUTPUT_TOKENS: usize = 10_000;

/// 单会话输出缓冲：只保留尾部 `MAX_OUTPUT_BYTES`，`total` 是累计写入字节数
/// （绝对偏移），读取方按偏移取增量，缓冲裁剪后自动从可读起点开始。
#[derive(Default)]
pub struct OutputBuffer {
    bytes: VecDeque<u8>,
    total: u64,
}

impl OutputBuffer {
    pub fn push(&mut self, chunk: &[u8]) {
        self.total = self.total.saturating_add(chunk.len() as u64);
        self.bytes.extend(chunk);
        if self.bytes.len() > MAX_OUTPUT_BYTES {
            let excess = self.bytes.len() - MAX_OUTPUT_BYTES;
            self.bytes.drain(..excess);
        }
    }

    /// 返回自 `offset` 起的新增文本与新的读取偏移。
    ///
    /// 偏移早于缓冲起点（被 1 MiB 上限裁掉）时从当前缓冲起点开始。
    pub fn read_delta(&self, offset: u64) -> (String, u64) {
        let base = self.total - self.bytes.len() as u64;
        let start = offset.max(base);
        let from = (start - base) as usize;
        let (head, tail) = self.bytes.as_slices();
        let mut raw =
            Vec::with_capacity(head.len() + tail.len() - from.min(head.len() + tail.len()));
        if from < head.len() {
            raw.extend_from_slice(&head[from..]);
            raw.extend_from_slice(tail);
        } else if from - head.len() < tail.len() {
            raw.extend_from_slice(&tail[from - head.len()..]);
        }
        (String::from_utf8_lossy(&raw).into_owned(), self.total)
    }
}

/// 按模型 token 预算截断文本，返回 (截断后文本, 原始 token 数)。
///
/// 未超预算时原 token 数为 None（调用方不输出该字段）。
pub fn truncate_output(text: &str, max_tokens: usize) -> (String, Option<usize>) {
    let budget = max_tokens.max(1) * 4;
    if text.len() <= budget {
        return (text.to_string(), None);
    }
    let head = budget / 4;
    let tail = budget - head;
    let head_text = &text[..floor_char_boundary(text, head)];
    let tail_text = &text[ceil_char_boundary(text, text.len() - tail)..];
    (
        format!(
            "{head_text}\n…[truncated {} chars]…\n{tail_text}",
            text.len() - budget
        ),
        Some(text.len().div_ceil(4)),
    )
}

/// 向下取最近的 UTF-8 字符边界（多字节字符不被截半）。
fn floor_char_boundary(text: &str, mut index: usize) -> usize {
    index = index.min(text.len());
    while index > 0 && !text.is_char_boundary(index) {
        index -= 1;
    }
    index
}

/// 向上取最近的 UTF-8 字符边界。
fn ceil_char_boundary(text: &str, mut index: usize) -> usize {
    index = index.min(text.len());
    while index < text.len() && !text.is_char_boundary(index) {
        index += 1;
    }
    index
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn delta_reads_only_new_bytes() {
        let mut buffer = OutputBuffer::default();
        buffer.push(b"hello ");
        let (first, offset) = buffer.read_delta(0);
        assert_eq!(first, "hello ");
        buffer.push(b"world");
        let (second, _) = buffer.read_delta(offset);
        assert_eq!(second, "world");
    }

    #[test]
    fn buffer_keeps_tail_and_reads_from_trimmed_start() {
        let mut buffer = OutputBuffer::default();
        let chunk = vec![b'a'; MAX_OUTPUT_BYTES];
        buffer.push(&chunk);
        buffer.push(b"TAIL");
        let (delta, _) = buffer.read_delta(0);
        assert!(delta.ends_with("TAIL"));
        assert_eq!(delta.len(), MAX_OUTPUT_BYTES);
    }

    #[test]
    fn truncation_keeps_head_and_tail_with_token_count() {
        let text = format!("{}{}", "A".repeat(100), "Z".repeat(100));
        let (truncated, original) = truncate_output(&text, 10);
        assert!(truncated.starts_with("AAAAAAAA"));
        assert!(truncated.ends_with("ZZZZZZZZ"));
        assert!(truncated.contains("truncated"));
        assert_eq!(original, Some(text.len().div_ceil(4)));
    }

    #[test]
    fn truncation_is_noop_within_budget() {
        let (text, original) = truncate_output("short", 10);
        assert_eq!(text, "short");
        assert_eq!(original, None);
    }

    #[test]
    fn truncation_respects_utf8_boundaries() {
        let text = "中".repeat(100);
        let (truncated, _) = truncate_output(&text, 2);
        assert!(truncated.is_char_boundary(0));
        assert!(std::str::from_utf8(truncated.as_bytes()).is_ok());
    }
}
