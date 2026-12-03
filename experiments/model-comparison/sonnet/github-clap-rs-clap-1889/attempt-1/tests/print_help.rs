use clap::{App, Arg};
use std::process::Command;

fn app() -> App<'static> {
    App::new("test").arg(Arg::new("app").index(1))
}

#[test]
fn print_help_matches_short_help() {
    if std::env::var("CLAP_PRINT_HELP_CHILD").is_ok() {
        app().print_help().unwrap();
        return;
    }

    let mut expected = Vec::new();
    app().write_help(&mut expected).unwrap();
    let expected = String::from_utf8(expected).unwrap();

    let out = Command::new(std::env::current_exe().unwrap())
        .args(&[
            "print_help_matches_short_help",
            "--exact",
            "--nocapture",
            "--test-threads=1",
        ])
        .env("CLAP_PRINT_HELP_CHILD", "1")
        .output()
        .unwrap();
    let stdout = String::from_utf8(out.stdout).unwrap();

    assert!(
        stdout.contains(expected.trim_end()),
        "print_help output differs from short help.\nexpected:\n{}\ngot:\n{}",
        expected,
        stdout
    );
}
