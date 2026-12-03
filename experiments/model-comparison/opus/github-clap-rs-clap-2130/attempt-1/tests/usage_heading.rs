mod utils;

use clap::{App, AppSettings};

static USAGE_HEADING_HELP: &str = "MyApp 1.0

USAGE:
    MyApp

FLAGS:
    -h, --help       Prints help information
    -V, --version    Prints version information";

// Issue #2130: the `USAGE:` heading must be emitted through the
// `{usage-heading}` template tag so it can be colored like other headings.
#[test]
fn usage_heading_template_tag() {
    let app = App::new("MyApp")
        .version("1.0")
        .setting(AppSettings::ColoredHelp)
        .help_template("{bin} {version}\n\n{usage-heading}\n    {usage}\n\n{all-args}");
    assert!(utils::compare_output(
        app,
        "MyApp --help",
        USAGE_HEADING_HELP,
        false
    ));
}
