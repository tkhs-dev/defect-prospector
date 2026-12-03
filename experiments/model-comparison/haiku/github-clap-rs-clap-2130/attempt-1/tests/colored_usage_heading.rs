mod utils;

use clap::{App, AppSettings};

// The `Usage:` heading is produced by the `{usage-heading}` template tag, which is
// the piece that gets colored when `AppSettings::ColoredHelp` is set. Before the fix
// the heading was hard-coded in the template and could not be rendered through the
// colored path, so this tag was unknown and the literal text was printed instead.
#[test]
fn usage_heading_template_tag_is_rendered_with_colored_help() {
    let app = App::new("MyApp")
        .setting(AppSettings::ColoredHelp)
        .help_template("{usage-heading}\n    {usage}");
    assert!(utils::compare_output(app, "MyApp --help", "USAGE:\n    MyApp", false));
}
