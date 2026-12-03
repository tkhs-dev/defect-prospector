use clap::{App, ErrorKind};

#[test]
fn usage_heading_template_tag() {
    let err = App::new("MyApp")
        .help_template("{usage-heading}\n    {usage}\n")
        .try_get_matches_from(vec!["myapp", "--help"])
        .unwrap_err();
    assert_eq!(err.kind, ErrorKind::DisplayHelp);
    assert_eq!(err.to_string(), "USAGE:\n    myapp\n\n");
}
