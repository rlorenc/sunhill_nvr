# Historical 2.x fixtures - not a 3.0.0 acceptance suite

These modules are retained verbatim for regression coverage porting. They require the removed local database constructors, schemas or SQL. They are intentionally outside unittest discovery and excluded from pytest. Their presence does not provide a fallback in the installed application. The executable runtime and installer use native MariaDB only. No test in this directory is counted as a 3.0.0 pass.
