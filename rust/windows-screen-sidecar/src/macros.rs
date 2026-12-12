//! sidecar 内部通用宏。

/// 写一条诊断日志到 stderr；写入失败时直接丢弃，不 panic。
///
/// sidecar 的 stdin/stdout/stderr 管道由 Worker 进程持有，Worker 退出后读端关闭。
/// 标准库的 `eprintln!` 写失败会 panic；若 panic 钩子也用 `eprintln!`，会在钩子内
/// 二次 panic 并 abort（WER 记一条 0xC0000409 崩溃）。诊断日志在管道断开后丢弃即可。
///
/// 用完全限定调用写 stderr，调用处不需要 `use std::io::Write`。
macro_rules! log_stderr {
    ($($arg:tt)*) => {{
        let _ = std::io::Write::write_fmt(&mut std::io::stderr(), format_args!($($arg)*));
    }};
}
