from unittest.mock import MagicMock, patch

from cjob.config import Settings
from cjob.watcher import main


def test_touches_liveness_before_first_cycle_and_at_cycle_end():
    events = []

    def stop(_seconds):
        events.append("sleep")
        main._shutdown = True

    def record(name):
        return lambda *args, **kwargs: events.append(name)

    liveness = MagicMock()
    liveness.touch.side_effect = record("touch")
    with (
        patch.multiple(
            main,
            _shutdown=False,
            LIVENESS_PATH=liveness,
            get_settings=MagicMock(return_value=Settings()),
            k8s_config=MagicMock(),
            start_http_server=MagicMock(),
            signal=MagicMock(),
            create_session=MagicMock(),
            list_cjob_k8s_jobs=record("list"),
            reconcile_cycle=record("reconcile"),
            sync_node_resources=MagicMock(),
            sync_flavor_quotas=MagicMock(),
            sync_resource_quotas=MagicMock(),
        ),
        patch.object(main.time, "sleep", stop),
    ):
        main.run()

    assert events == ["touch", "list", "reconcile", "touch", "sleep"]
