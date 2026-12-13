// Agent lanes (COWORK_ZONE.md §15): one lane per zone member showing what
// it is working on and how long its lease has left.
//
// A member with no leased task shows "idle" rather than being hidden --
// an empty zone should look empty, not look like it has no agents.

import type { MemberSummary, TaskSummary } from "../../api/cowork";
import { HudEmptyState, HudPanel } from "../../components/Hud/HudPanel";

interface AgentLanesProps {
  members: MemberSummary[] | null;
  tasks: TaskSummary[] | null;
  now: number;
}

/** Seconds left on a lease, floored at zero.
 *
 * An expired-but-unswept lease shows 0 rather than a negative number:
 * the sweeper runs on an interval, so "past due, not yet reclaimed" is a
 * real state the panel can catch mid-flight. */
function leaseSecondsLeft(expiresAt: string | null, now: number): number | null {
  if (expiresAt === null) return null;
  return Math.max(0, Math.round((new Date(expiresAt).getTime() - now) / 1000));
}

export function AgentLanes({ members, tasks, now }: AgentLanesProps) {
  if (members === null) return <HudPanel title="Agent lanes"><HudEmptyState>Backend unreachable.</HudEmptyState></HudPanel>;
  if (members.length === 0)
    return <HudPanel title="Agent lanes"><HudEmptyState>No members registered.</HudEmptyState></HudPanel>;

  const active = new Map<string, TaskSummary>();
  for (const task of tasks ?? []) {
    if (task.lease_owner && (task.status === "leased" || task.status === "running")) {
      active.set(task.lease_owner, task);
    }
  }

  return (
    <HudPanel title="Agent lanes">
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {members.map((member) => {
          const task = active.get(member.agent_name);
          const left = leaseSecondsLeft(task?.lease_expires_at ?? null, now);
          return (
            <div
              key={member.agent_name}
              className="rounded border border-hud-accent/15 bg-hud-panel/40 p-2"
            >
              <div className="flex items-center justify-between">
                <span className="truncate text-xs text-hud-text">{member.agent_name}</span>
                <span
                  className={`font-hud-mono text-[10px] ${task ? "text-hud-good" : "text-hud-text-faint"}`}
                >
                  {task ? task.status : "idle"}
                </span>
              </div>
              {task ? (
                <>
                  <p className="mt-1 truncate font-hud-mono text-[10px] text-hud-text-faint">
                    {task.task_type} · {task.id.slice(0, 8)}
                  </p>
                  <p className="font-hud-mono text-[10px] text-hud-accent/70">
                    lease {left}s · attempt {task.attempt_count}/{task.max_attempts}
                  </p>
                </>
              ) : (
                <p className="mt-1 font-hud-mono text-[10px] text-hud-text-faint">
                  no task leased
                </p>
              )}
            </div>
          );
        })}
      </div>
    </HudPanel>
  );
}
