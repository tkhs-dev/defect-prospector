use clap::{App, Arg};
use std::env;
use std::process::Command;

const CHILD_ENV: &str = "CLAP_PRINT_HELP_TEST_CHILD";
const MARKER: &str = "----CLAP-HELP-BEGIN----";
const END_MARKER: &str = "----CLAP-HELP-END----";

fn app() -> App<'static> {
    App::new("claptest").arg(Arg::new("app").index(1))
}

// `print_help()` writes to stdout, so we re-run this test binary as a child
// process and capture what it printed. It must match `-h`/`write_help()` output
// (short help), not the long help.
#[test]
fn print_help_uses_short_help() {
    if env::var_os(CHILD_ENV).is_some() {
        println!("{}", MARKER);
        app().print_help().unwrap();
        println!("{}", END_MARKER);
        return;
    }

    let exe = env::current_exe().unwrap();
    let output = Command::new(exe)
        .args(&[
            "print_help_uses_short_help",
            "--exact",
            "--nocapture",
            "--test-threads=1",
        ])
        .env(CHILD_ENV, "1")
        .output()
        .unwrap();
    assert!(output.status.success(), "child process failed");

    let stdout = String::from_utf8(output.stdout).unwrap();
    let start = stdout.find(MARKER).expect("missing begin marker") + MARKER.len() + 1;
    let end = stdout.find(END_MARKER).expect("missing end marker");
    let printed = &stdout[start..end];

    let mut expected = Vec::new();
    app().write_help(&mut expected).unwrap();
    let expected = String::from_utf8(expected).unwrap();

    assert_eq!(printed.trim_end(), expected.trim_end());
}
