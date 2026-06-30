Read the three skills. Here's the actual state of this codebase, not the state you think it's in.

The biggest thing first, because it changes everything below: the fixes you think landed didn't land. agent.py imports core.improver and state.temp_db. The TaskRequirements and framework_lock system, the requirements extraction step, the _PLAN_PROMPT.format(requirements=...) injection, all of that exists in the root level improver.py and temp_db.py, which nothing imports. The live core/improver.py is the older, simpler version with no requirements extraction at all. Same story with core/validator.py: it imports build_framework_contamination_errors from validation_utils.py and never calls it anywhere in _deterministic_checks. Dead import. The framework lock check doesn't run in the live path, period.

This is the root duplication problem from your memory, except it's worse than "dead files diverging" because the newer, better code is sitting in the dead copy, and the live code is the stale one. Ctrl Z on believing that batch fix shipped.

engineering debug

Trace assuming tests pass, real use fails.

Hypothesis 1 (confirmed, not hypothetical): validator crashes on every real multi step task.

core/validator.py calls trim_tool_output(o, max_tokens=120) inside _llm_check and _is_stalled. Check the imports at the top of that file: os, HumanMessage, Dispatcher, get_refiner_llm, log, RunState, build_framework_contamination_errors. There is no from context_trimmer import trim_tool_output. Any task that reaches the LLM semantic check path, where deterministic checks pass and it is not stalled, throws NameError: name 'trim_tool_output' is not defined. This is the exact bug from your memory that you believe is fixed. It is not fixed in the version of core/validator.py you just gave me. Unit tests won't catch this unless they exercise _llm_check specifically, and test_validator_repeated_failures.py only tests _is_stalled directly via Validator.__new__, bypassing __init__ and never calling _llm_check. That's why it passes tests and dies in production.

Hypothesis 2: MCP tools silently vanish.

mcp/__init__.py and mcp/mcp_tools.py still exist at repo root, parallel to the canonical tools/mcp/. main.py does sys.path.insert(0, _REPO_ROOT). mcp_manager.py does from mcp import ClientSession, StdioServerParameters, expecting the real SDK. With repo root at the front of sys.path, that import resolves to your local mcp/ package instead, which has no ClientSession. mcp_manager.py fails to import. register_mcp_tools() in tools/mcp/mcp_tools.py catches that with a bare except Exception, logs it, and returns silently. Net effect: zero MCP tools loaded, no crash, no visible error unless someone reads codi.log. Filesystem, memory, GitHub, Playwright, and fetch all disappear. A unit test that mocks the registry never exercises real sys.path resolution, so it passes clean.

Hypothesis 3: framework constraints are advertised but never enforced.

Already covered above. Dead code path. If a demo task says "use FastAPI," nothing stops the coder LLM from writing Flask. The correction loop in Improver.improve() in the root version references state.requirements, but the canonical RunState, the one actually instantiated in agent.py, has no requirements attribute. If anyone ever imports the live core/improver.py improve() current version, doc 37, it doesn't reference state.requirements either, so no crash there, just silent absence of the feature. Don't conflate "doesn't crash" with "works."

Hypothesis 4, the one you already know: validator fires LLM semantic checks after every step, not just plan completion.

Confirmed in core/validator.py._deterministic_checks. It returns an empty string, meaning deterministic pass, the instant the most recent tool result is a successful write, regardless of whether state.iteration < len(state.plan_steps). Then _llm_check runs and may say "done" after step one of a three step plan because the prompt only sees recent_tool_outputs(5) with no explicit plan progress signal beyond a text blob. This causes premature termination on multi file tasks and matches your EC2 log finding exactly. Still present.

engineering code review

Minimum to demo.

I'm not giving you a full review pass. You didn't ask for one. Minimum to demo means what currently breaks a live walkthrough.

1. trim_tool_output NameError
File: core/validator.py
Why it kills the demo: Any task requiring more than one deterministic pass cycle crashes the agent loop mid run. This is your single highest priority fix.


2. mcp/ shadows real SDK
File: repo root mcp/ directory
Why it kills the demo: If your demo touches Git, GitHub, or filesystem MCP tools, they're silently absent. Delete the root mcp/ directory entirely. It's a pure duplicate of tools/mcp/.


3. Validator plan blindness
File: core/validator.py._deterministic_checks
Why it kills the demo: Multi file demo tasks such as "create three files" will stop after file one looking done. If your demo script has more than one file write step, this is visible on stage.


4. Requirements and framework lock feature doesn't exist in the live path
Files: core/improver.py, state/temp_db.py
Why it kills the demo: If your demo claims "tell it FastAPI and it won't mix in Flask," that claim is currently false. Either wire in the root version's logic or don't promise that behavior live.


5. Root level duplicate modules
Files: improver.py, planner.py, quick_actions.py, prompts.py, temp_db.py, local/*.py, mcp/*.py
Why it kills the demo: Not a demo day crash risk by themselves because nothing currently does a bare import improver, but it's a landmine. The next person, or future you during a panic edit, who edits the wrong copy will edit dead code and think they fixed something.


6. AIR_LLM_URL placeholder default
File: config.py
Why it kills the demo: If MODE=hybrid and Ollama isn't running, hybrid mode tries to connect to a literal 192.168.1.XXX host before falling back to cloud, adding a multi second hang on every cold call. Fine in local mode, annoying live if you're in hybrid.



What's actually fine for a demo as is: the dispatcher's JSON repair and normalization is solid, the content first executor path for large HTML and CSS is a genuinely good design, and the fast path quick actions for simple file creation work and bypass the buggy validator entirely, so simple "create index.html" demos will work even with bug one present. Multi step ones won't.

My actual recommendation: fix bug one with a one line import and bug two by deleting a directory before anything else. Those two are five minutes combined and they're the difference between "agent works" and "agent crashes on stage." Bugs three and four are real but won't crash anything. They'll just make the agent look less smart than advertised, which you can work around by scripting demo tasks that complete in one step.

engineering testing strategy

Integration suite for the full loop.

Your instinct to test the chain instead of units is correct, and it's why you haven't caught bugs one and two. Your existing tests, test_import_compat.py and test_validator_repeated_failures.py, instantiate classes via __new__ and call private methods directly, which structurally cannot catch import time failures or cross module wiring breaks.

Test 0: wiring sanity. Cheapest, highest value. Write this first.

def test_validator_llm_check_does_not_crash():
    state = RunState(user_input="x", iteration=2, max_iterations=8)
    state.add_tool_result("write_file", "ok", "Written 10 chars to a.py")
    v = Validator()
    # must not raise NameError — this alone would have caught bug #1
    v.validate(state)

This single test, run for real rather than via __new__, catches the exact NameError because it exercises the actual import surface of the module.

Test 1: real sys.path import resolution check.

def test_mcp_package_does_not_shadow_sdk():
    import mcp
    assert hasattr(mcp, "ClientSession"), (
        "local mcp/ package is shadowing the real MCP SDK; "
        "delete repo-root mcp/ directory"
    )

Run this in CI with the repository's actual sys.path setup, the same way main.py does with repo root inserted first, not in isolation. This catches bug two in seconds instead of during a demo.

Test 2: planner to improver to executor to dispatcher to validator. Real multi step task with mocked LLM only at the boundary.

Mock get_refiner_llm() and get_coder_llm() to return scripted responses, a three step plan followed by three scripted tool call JSON bundles, but let everything else run for real. Use the real Dispatcher, real ToolRegistry with tools.local.file_tools registered, and real filesystem writes to a temporary directory.

def test_full_loop_completes_all_plan_steps(tmp_path, monkeypatch):
    monkeypatch.setenv("CODI_WORKING_DIR", str(tmp_path))
    registry = ToolRegistry()
    register_file_tools(registry)  # real, no MCP needed

    fake_plan = '{"plan":"x","steps":["write a.py","write b.py","write c.py"]}'
    fake_steps = [
        '{"step":"write a.py","done":false}',
        '{"step":"write b.py","done":false}',
        '{"step":"write c.py","done":false}',
        '{"step":"","done":true}',
    ]
    fake_actions = [
        '{"action":"tool_call","tools":[{"name":"write_file","args":{"path":"a.py","content":"1"}}]}',
        '{"action":"tool_call","tools":[{"name":"write_file","args":{"path":"b.py","content":"2"}}]}',
        '{"action":"tool_call","tools":[{"name":"write_file","args":{"path":"c.py","content":"3"}}]}',
    ]
    # patch Improver.llm and Executor.llm .invoke to pop from these queues in order

    agent = CodiAgent(registry=registry)
    result = agent.invoke({"input": "create a.py b.py and c.py", "history": ""})

    assert (tmp_path / "a.py").exists()
    assert (tmp_path / "b.py").exists()
    assert (tmp_path / "c.py").exists()
    # this is the one that currently fails
    # validator's deterministic check will see a.py's success and may terminate early

This is the test that exposes bug three directly. c.py never gets written because the validator declares victory after a.py.

Test 3: correction loop actually retries with the correction text instead of silently dropping it.

Script the coder LLM to fail once with a bad tool name. Assert Improver.improve() gets called. Assert the next coder prompt contains the correction string. Assert the retry succeeds. This tests the improver, executor, and validator feedback edge specifically, which none of your current tests touch.

Test 4: dispatcher schema repair under real malformed LLM output.

Feed genuinely malformed strings, truncated JSON in the middle of a content string, action as tool name, missing tools[] wrapper, through Dispatcher.dispatch() and assert the tool actually runs. You have the repair logic. You don't have tests proving the repair logic survives contact with the rest of the pipeline. For example, does a repaired but truncated write_file content still pass the validator's deterministic check as "ok" when it shouldn't?

What to skip: don't bother integration testing the Air LLM or cloud provider paths for now. Those are network dependent, and your actual risk surface right now is entirely in the local mode wiring. Mock at the LLM boundary, not deeper, or you're back to testing units.

Run test zero and test one today. They're each under ten lines and they would have caught both of your worst bugs before they ever reached a demo.