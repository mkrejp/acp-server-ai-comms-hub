import json
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import worker as w

A = "chatgpttesterverifier"
B = "chatgptsecuritywatch"
TASK = str(uuid4())

def item(skill="qa-review", to=A, gate=None, sender="admin"):
    return {"id":TASK, "status":{"state":"TASK_STATE_SUBMITTED"},
            "metadata":{"hub":{"to":to,"from":sender,"gate":gate,"skill":skill}},
            "history":[{"metadata":{"author":sender},"parts":[{"text":"[public-source]\nPublic QA fixture."}]}]}

class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        p = patch.dict(os.environ, {"STATE_FILE":self.temp.name+"/state.sqlite",
             "FLEET_DAILY_MODEL_CALLS":"25","DAILY_MODEL_CALLS_PER_HELPER":"1","ALLOWED_TASK_SENDERS":"admin"})
        p.start()
        self.addCleanup(p.stop)
        w.init()

    def test_new_roles_individually_enabled_and_pace_limited(self):
        self.assertEqual(w.AGENTS["chatgptcoder"][:3], ("gpt-6.2-sol", "medium", "code-draft"))
        self.assertEqual(w.AGENTS["chatgptallpurpose"][:3], ("gpt-6-luna", "low", "general-help"))
        with patch.dict(os.environ, {"RUNNER_ENABLED":"1","ENABLED_HELPERS":"chatgptcoder"}):
            self.assertEqual(w.enabled_agents(), {"chatgptcoder"})
        with patch.dict(os.environ, {"RUNNER_ENABLED":"1","ENABLED_HELPERS":"unknown"}):
            with self.assertRaises(ValueError): w.enabled_agents()
        self.assertFalse(w.allowed_pace({"level":"DEV SLOW"},"chatgptallpurpose"))
        self.assertTrue(w.allowed_pace({"level":"HALF"},"chatgptallpurpose"))

    def test_personalista_status_is_opt_in_and_fixed(self):
        agent = "chatgptpersonalista"
        self.assertEqual(w.AGENTS[agent][:3], ("gpt-6.2-sol", "medium", "fleet-advice"))
        for opt_in in ("0", "1"):
            with self.subTest(opt_in=opt_in), patch.dict(os.environ, {"PERSONALISTA_BOARD_STATUS":opt_in, "DAILY_MODEL_CALLS_PER_HELPER":"2"}):
                task = str(uuid4())
                fixture = item(skill="fleet-advice", to=agent)
                fixture["id"] = task
                w.enqueue(agent, [task])
                def mcp(a,n,args):
                    self.assertEqual(a, agent)
                    if n == "a2a_inbox": return {"paused":False,"inbox":[fixture]}
                    if n == "fleet_speed_get": return {"level":"HALF"}
                    return {}
                with patch.object(w,"mcp",side_effect=mcp) as tool, patch.object(w,"run_model",return_value=("Do not post this.",{})):
                    self.assertEqual(w.process(agent, task),"completed")
                    posts = [c.args[2] for c in tool.call_args_list if c.args[1] == "post_message"]
                    if opt_in == "0":
                        self.assertEqual(posts, [])
                    else:
                        self.assertEqual(posts, [{"thread_id":"team-ai-resources-mgmt",
                                                  "message":"Fleet review completed. See the original authorized ACP task.",
                                                  "notify":False}])

    def test_marketer_is_opt_in_and_does_not_run_at_dev_slow(self):
        agent = "chatgptmarketer"
        self.assertEqual(w.AGENTS[agent][:3], ("gpt-6.2-sol", "medium", "marketing-plan"))
        self.assertFalse(w.allowed_pace({"level":"DEV SLOW"},agent))
        self.assertTrue(w.allowed_pace({"level":"HALF"},agent))
        with patch.dict(os.environ, {"RUNNER_ENABLED":"1","ENABLED_HELPERS":agent}):
            self.assertEqual(w.enabled_agents(), {agent})
        t = item(skill="marketing-plan", to=agent)
        self.assertIsNotNone(w.select_task(agent, TASK, {"paused":False,"inbox":[t]}))
        t["history"][0]["parts"][0]["text"] = "Client record or invoice"
        self.assertIsNone(w.source_text(t, "admin"))

    def test_webcrawler_is_opt_in_paid_role_not_run_at_dev_slow(self):
        agent = "chatgptwebcrawler"
        self.assertEqual(w.AGENTS[agent][:3], ("gpt-6.2-sol", "medium", "web-source-review"))
        self.assertFalse(w.allowed_pace({"level":"DEV SLOW"},agent))
        self.assertTrue(w.allowed_pace({"level":"HALF"},agent))
        with patch.dict(os.environ, {"RUNNER_ENABLED":"1","ENABLED_HELPERS":agent}):
            self.assertEqual(w.enabled_agents(), {agent})
        t = item(skill="web-source-review", to=agent)
        self.assertIsNotNone(w.select_task(agent, TASK, {"paused":False,"inbox":[t]}))
        self.assertIsNone(w.select_task(A, TASK, {"paused":False,"inbox":[t]}))

    def test_casebook_loads_only_requested_current_notes_for_securitywatch(self):
        records = [
            {"id":"revision-one","state":"fixed","review_by":"2099-01-01","approved_summary":"Approved fix summary."},
            {"id":"unrelated","state":"open","review_by":"2099-01-01","approved_summary":"Excluded other note."},
            {"id":"expired","state":"exception","review_by":"2000-01-01","approved_summary":"No longer approved."},
        ]
        src = "casebook: revision-one\nPublic current evidence."
        with patch.dict(os.environ, {"SECURITY_CASEBOOK_JSON":json.dumps(records)}):
            result = w.security_context(B,src)
            self.assertIn("Approved fix summary.",result)
            self.assertIn("Public current evidence.",result)
            self.assertNotIn("Excluded other note.",result)
            self.assertNotIn("No longer approved.",result)
            self.assertEqual(w.security_context(A,src),src)
            self.assertEqual(w.security_context(B,"Public current evidence."),"Public current evidence.")
            for selector in ("expired","missing","revision-one,revision-one","revision-one,unrelated,expired","../../private"):
                self.assertIsNone(w.security_context(B, "casebook: "+selector+"\nPublic current evidence."))
        with patch.dict(os.environ, {"SECURITY_CASEBOOK_JSON":"not json"}):
            self.assertIsNone(w.security_context(B,src))

    def test_casebook_missing_or_private_task_spends_no_model_call(self):
        fixture = item(skill="defensive-review", to=B)
        for tag in ("[public-source]\n", ""):
            fixture["history"][0]["parts"][0]["text"] = tag + "casebook: missing\nCurrent evidence."
            with patch.dict(os.environ, {"SECURITY_CASEBOOK_JSON":"[]"}):
                with patch.object(w,"mcp",side_effect=[{"paused":False,"inbox":[fixture]},{"level":"HALF"}]) as mcp, patch.object(w,"reserve") as reserve, patch.object(w,"run_model") as model:
                    self.assertEqual(w.process(B,TASK),"held")
                    reserve.assert_not_called()
                    model.assert_not_called()
                    self.assertEqual([x.args[1] for x in mcp.call_args_list], ["a2a_inbox","fleet_speed_get"])

    def test_inbox_only_rejects_all_model_work_without_claim_or_reservation(self):
        for agent, selector in [(a, v[2]) for a,v in w.AGENTS.items()]:
            with self.subTest(agent=agent), patch.dict(os.environ, {"RUNNER_INBOX_ONLY":"1","OPENAI_API_KEY":""}):
                with patch.object(w,"mcp",return_value={"paused":False,"inbox":[item(skill=selector,to=agent)]}) as m, patch.object(w,"reserve") as reserve, patch.object(w,"run_model") as model:
                    self.assertEqual(w.process(agent,TASK),"not_eligible")
                    m.assert_called_once_with(agent,"a2a_inbox",{})
                    reserve.assert_not_called()
                    model.assert_not_called()

    def test_inbox_only_can_complete_an_authorized_helm_check_without_a_key(self):
        with patch.dict(os.environ, {"RUNNER_INBOX_ONLY":"1","OPENAI_API_KEY":""}):
            def result(a,n,args):
                return {"paused":False,"inbox":[item(skill="helm-inbox-check")]} if n=="a2a_inbox" else {}
            with patch.object(w,"mcp",side_effect=result) as m, patch.object(w,"reserve") as reserve, patch.object(w,"run_model") as model:
                self.assertEqual(w.process(A,TASK),"inbox_checked")
                self.assertEqual([x.args[1] for x in m.call_args_list],["a2a_inbox","a2a_claim","a2a_update"])
                reserve.assert_not_called()
                model.assert_not_called()

    def test_active_railway_runner_requires_real_mount(self):
        for on_disk in (False, True):
            with self.subTest(on_disk=on_disk), patch.dict(os.environ, {"RAILWAY_ENVIRONMENT_ID":"fixture","RAILWAY_VOLUME_MOUNT_PATH":"/data"}), patch.object(w.os.path,"ismount",return_value=on_disk), patch.object(w.os,"geteuid",return_value=10001):
                if on_disk:
                    w.configure_runtime(True)
                    self.assertEqual(os.environ["STATE_FILE"], "/data/runner-state/fleet.sqlite")
                else:
                    with self.assertRaises(RuntimeError): w.configure_runtime(True)

    def test_root_cannot_start_without_volume(self):
        with patch.object(w.os,"geteuid",return_value=0), patch.object(w.os.path,"ismount",return_value=False):
            with self.assertRaises(RuntimeError): w.configure_runtime(False)

    def test_root_bootstrap_drops_privileges_before_the_worker(self):
        simulated_uid = [0]
        with patch.dict(os.environ, {"RAILWAY_ENVIRONMENT_ID":"fixture","RAILWAY_VOLUME_MOUNT_PATH":"/data"}), patch.object(w.os.path,"ismount",return_value=True), patch.object(w.os,"geteuid",side_effect=lambda:simulated_uid[0]), patch.object(w.os,"getuid",side_effect=lambda:simulated_uid[0]), patch.object(w.os,"getgid",return_value=10001), patch.object(w.os,"mkdir"), patch.object(w.os,"open",return_value=3) as op, patch.object(w.os,"fchmod"), patch.object(w.os,"fchown") as chown, patch.object(w.os,"close"), patch.object(w.os,"setgroups") as groups, patch.object(w.os,"setgid") as gid, patch.object(w.os,"setuid",side_effect=lambda uid:simulated_uid.__setitem__(0,uid)):
            w.configure_runtime(True)
            op.assert_called_once_with("/data/runner-state",os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            chown.assert_called_once_with(3,10001,10001)
            groups.assert_called_once_with([])
            gid.assert_called_once_with(10001)
            self.assertEqual(simulated_uid,[10001])

    def test_wake_payloads(self):
        self.assertEqual(w.event_ids({"taskId":TASK}),[TASK])
        self.assertEqual(w.event_ids({"event":"dispatch_wake","task_ids":[TASK,TASK]}),[TASK])
        self.assertEqual(w.event_ids({"event":"a2a_task","task_id":TASK}),[TASK])
        with self.assertRaises(ValueError): w.event_ids({"taskId":TASK,"message":"ignored"})
        with self.assertRaises(ValueError): w.event_ids({"event":"board_notify","task_id":TASK})

    def test_restart_no_duplicate(self):
        self.assertTrue(w.enqueue(A,[TASK]))
        self.assertEqual(w.take(),(A,TASK))
        w.init()
        self.assertTrue(w.enqueue(A,[TASK]))
        self.assertIsNone(w.take())

    def test_budget_is_persistent_and_per_agent(self):
        t2=str(uuid4())
        w.enqueue(A,[TASK,t2]); w.enqueue(B,[TASK])
        self.assertTrue(w.reserve(A,TASK)); self.assertFalse(w.reserve(A,t2))
        w.init()
        self.assertFalse(w.reserve(A,t2)); self.assertTrue(w.reserve(B,TASK))

    def test_fleet_cap_is_shared_and_26th_call_waits_for_window(self):
        names = list(w.AGENTS)
        with patch.dict(os.environ, {"FLEET_DAILY_MODEL_CALLS":"25","DAILY_MODEL_CALLS_PER_HELPER":"25"}):
            with patch.object(w.time, "time", return_value=200000):
                for i in range(25):
                    task = str(uuid4())
                    agent = names[i % len(names)]
                    self.assertTrue(w.enqueue(agent,[task]))
                    self.assertTrue(w.reserve(agent,task))
                    self.assertFalse(w.reserve(agent,task))
                    self.assertEqual(w.take(),(agent, task))
                w.init()  # A restart does not reset reservations.
                extra = str(uuid4())
                self.assertTrue(w.enqueue(A,[extra]))
                self.assertFalse(w.reserve(A,extra))
            with patch.object(w.time, "time", return_value=286400):
                self.assertTrue(w.reserve(A,extra))

    def test_fleet_cap_bounds_configuration(self):
        with patch.dict(os.environ, {"FLEET_DAILY_MODEL_CALLS":"100","DAILY_MODEL_CALLS_PER_HELPER":"100"}):
            with w.db() as c:
                c.executemany("INSERT INTO jobs VALUES (?, ?, 'done', ?, ?)",
                              [(B,str(uuid4()),int(w.time.time()),int(w.time.time())) for _ in range(25)])
            extra = str(uuid4())
            self.assertTrue(w.enqueue(A,[extra]))
            self.assertFalse(w.reserve(A,extra))

    def test_negative_authz_and_possible_replay(self):
        for t in (item(to=B),item(gate="secret"),item(sender="other")):
            self.assertIsNone(w.select_task(A,TASK,{"paused":False,"inbox":[t]}))
        self.assertIsNone(w.select_task(A,TASK,{"paused":True,"inbox":[item()]}))
        self.assertFalse(w.allowed_pace({"level":"STOP"})); self.assertFalse(w.allowed_pace({}))
        self.assertTrue(w.allowed_pace({"level":"DEV_SLOW"}))

    def test_claim_and_reply(self):
        w.enqueue(A,[TASK])
        def result(a,n,args):
            self.assertEqual(a,A)
            if n=="a2a_inbox": return {"paused":False,"inbox":[item()]}
            if n=="fleet_speed_get": return {"level":"HALF"}
            return {}
        with patch.object(w,"mcp",side_effect=result) as m, patch.object(w,"run_model",return_value=("QA",{})) as model:
            self.assertEqual(w.process(A,TASK),"completed")
            model.assert_called_once_with(A,"Public QA fixture.")
            tools=[c.args[1] for c in m.call_args_list]
            self.assertIn("a2a_claim",tools); self.assertEqual(tools[-1],"a2a_update")

    def test_card_wake_uses_no_model(self):
        w.enqueue(A,[TASK])
        def result(a,n,args):
            return {"paused":False,"inbox":[item(skill="helm-inbox-check")]} if n=="a2a_inbox" else {}
        with patch.object(w,"mcp",side_effect=result), patch.object(w,"run_model") as model:
            self.assertEqual(w.process(A,TASK),"inbox_checked")
            model.assert_not_called()

    def test_task_content_not_forwarded_without_opt_in(self):
        t=item()
        t["history"][0]["parts"][0]["text"]="private"
        self.assertIsNone(w.source_text(t,"admin"))
        t["history"][0]["parts"][0]["text"]="[public-source]\n[REDACTED by acp-hub]"
        self.assertIsNone(w.source_text(t,"admin"))

if __name__=="__main__":
    unittest.main()
