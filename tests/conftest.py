import pytest

from agentic_os.desktop import DESKTOP_GOAL_LOCK


@pytest.fixture(autouse=True)
def _release_desktop_goal_lock(request):
    """DESKTOP_GOAL_LOCK is process-global. A test that takes the desktop without running a
    whole goal would leave it held and hang every later desktop test, so free it."""
    yield
    if DESKTOP_GOAL_LOCK.acquire(blocking=False):
        DESKTOP_GOAL_LOCK.release()
    else:
        print(f"[conftest] {request.node.nodeid} left DESKTOP_GOAL_LOCK held; releasing")
        try:
            DESKTOP_GOAL_LOCK.release()
        except RuntimeError:
            pass
