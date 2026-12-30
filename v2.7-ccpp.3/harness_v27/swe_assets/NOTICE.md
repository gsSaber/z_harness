The editor and submit adapter are derived from SWE-agent 1.1.0, MIT license
(see LICENSE), commit 3ea751c087f32b16e039a2233dd6eefecef325d5.

- [edit_anthropic/bin/str_replace_editor](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/tools/edit_anthropic/bin/str_replace_editor) is itself adapted from the
  [Anthropic text editor](https://github.com/anthropics/anthropic-quickstarts/blob/main/computer-use-demo/computer_use_demo/tools/edit.py).
  The relevant C/C++ editing operations, line numbering and matching rules
  are retained. This version passes arguments as JSON, uses descriptor-based
  file access and private undo snapshots in the disposable container, and
  lets the existing v2.7 output policy truncate long observations. The
  disabled Python filemap, lint and window expansion paths are omitted.
- [review_on_submit_m/bin/submit](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/tools/review_on_submit_m/bin/submit)
  is adapted in swe_tools.py. It uses the task's existing diff and a
  solver-local stage, with the review message from the C/C++ run's
  swebench_live_ccpp.yaml. The original harness retains final patch selection.
