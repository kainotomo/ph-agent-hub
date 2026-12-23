"""Scratch: add frontend tests for run_id / started_at / UTC timestamps (Issue #793)."""
import pathlib

# --- NotificationBell: an offset-less timestamp is read as UTC -------------
p = pathlib.Path("frontend/src/shared/components/NotificationBell.test.tsx")
src = p.read_text()
old = '  it("keeps Clear read available when deletion fails", async () => {'
new = '''  it("reads an offset-less timestamp as UTC when showing the age", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-12-21T05:35:35Z"));
    mocks.getUnreadCount.mockResolvedValue({ count: 1 });
    mocks.listNotifications.mockResolvedValue({
      items: [
        {
          ...unreadNotification,
          // No zone designator: MariaDB handed the old API a naive value.
          created_at: "2026-12-21T05:30:35",
        },
      ],
      total: 1,
    });

    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      renderBell();
      await openBell(user);
      expect(await screen.findByText("5m ago")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps Clear read available when deletion fails", async () => {'''
assert src.count(old) == 1
p.write_text(src.replace(old, new, 1))
print("patched NotificationBell.test.tsx")

# --- StreamingProvider: records the run id ---------------------------------
p = pathlib.Path("frontend/src/providers/StreamingProvider.notifications.test.tsx")
src = p.read_text()
old = '''    expect(mocks.record).toHaveBeenCalledWith({
      session_id: "s1",
      outcome: "completed",
      started_at: "2026-11-27T09:00:00+00:00",
    });'''
new = '''    expect(mocks.record).toHaveBeenCalledWith({
      session_id: "s1",
      outcome: "completed",
      started_at: "2026-11-27T09:00:00+00:00",
      run_id: "r1",
    });'''
assert src.count(old) == 1
src = src.replace(old, new, 1)

old2 = '''  it("does not persist when the browser notification is suppressed", async () => {'''
new2 = '''  it("sends the run id alone when the run start time is unknown", async () => {
    setDocumentState({ visible: false, focused: false });
    const { result } = renderStore();
    act(() => {
      latestEvent().onEvent(finished);
    });

    await waitFor(() => expect(mocks.record).toHaveBeenCalledTimes(1));
    expect(mocks.record).toHaveBeenCalledWith({
      session_id: "s1",
      outcome: "completed",
      started_at: null,
      run_id: "r1",
    });
  });

  it("does not persist when the browser notification is suppressed", async () => {'''
assert src.count(old2) == 1
p.write_text(src.replace(old2, new2, 1))
print("patched StreamingProvider.notifications.test.tsx")

# --- useSessionStatusStream: forwards started_at on a finish ---------------
p = pathlib.Path("frontend/src/features/chat/hooks/useSessionStatusStream.test.ts")
src = p.read_text()
old = '''          finished: [
            { session_id: "s1", run_id: "r1", outcome: "completed", revision: 41 },
          ],'''
new = '''          finished: [
            {
              session_id: "s1",
              run_id: "r1",
              outcome: "completed",
              started_at: "2026-12-21T05:00:00Z",
              revision: 41,
            },
          ],'''
assert src.count(old) == 1
src = src.replace(old, new, 1)

old2 = '''        state: "finished",
        outcome: "completed",
        revision: 41,
      }),'''
new2 = '''        state: "finished",
        outcome: "completed",
        started_at: "2026-12-21T05:00:00Z",
        revision: 41,
      }),'''
assert src.count(old2) == 1
p.write_text(src.replace(old2, new2, 1))
print("patched useSessionStatusStream.test.ts")
