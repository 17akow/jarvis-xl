// Phase 7 Task 4: proves every HUD region renders its honest empty state
// without crashing -- both the "unreachable" (null) and "genuinely empty"
// (empty array/zero) cases, since the two must render DIFFERENT text (a
// fabrication risk fixed in this same phase: fetchWorkflows/fetchRecentFacts/
// fetchRecentAuditEntries now return null on failure specifically so these
// two states are distinguishable, not collapsed into one).

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AuditPanel } from "./AuditPanel";
import { AutomationPanel } from "./AutomationPanel";
import { KnowledgePanel } from "./KnowledgePanel";
import { MemoryPanel } from "./MemoryPanel";
import { VitalsPanel } from "./VitalsPanel";

describe("HUD panel empty states", () => {
  it("VitalsPanel: null health renders unreachable, not a faked status", () => {
    render(<VitalsPanel health={null} />);
    expect(screen.getByText("Backend unreachable.")).toBeInTheDocument();
  });

  it("VitalsPanel: real health renders each service/manager row honestly", () => {
    render(
      <VitalsPanel
        health={{
          status: "degraded",
          services: { claude: "unhealthy" },
          managers: { voice: "healthy" },
        }}
      />,
    );
    expect(screen.getByText("unhealthy")).toBeInTheDocument();
    expect(screen.getByText("healthy")).toBeInTheDocument();
  });

  it("MemoryPanel: null facts renders unreachable", () => {
    render(<MemoryPanel facts={null} />);
    expect(screen.getByText("Backend unreachable.")).toBeInTheDocument();
  });

  it("MemoryPanel: genuinely empty facts renders a distinct empty message", () => {
    render(<MemoryPanel facts={[]} />);
    expect(screen.getByText("No facts remembered yet.")).toBeInTheDocument();
  });

  it("KnowledgePanel: null summary renders unreachable", () => {
    render(<KnowledgePanel summary={null} />);
    expect(screen.getByText("Backend unreachable.")).toBeInTheDocument();
  });

  it("KnowledgePanel: zero documents renders a distinct empty message", () => {
    render(
      <KnowledgePanel
        summary={{ total_documents: 0, total_chunks: 0, pending_embeddings: 0, status: "ok" }}
      />,
    );
    expect(screen.getByText("No documents ingested yet.")).toBeInTheDocument();
  });

  it("AutomationPanel: null workflows renders unreachable", () => {
    render(<AutomationPanel workflows={null} notifications={null} />);
    expect(screen.getByText("Backend unreachable.")).toBeInTheDocument();
  });

  it("AutomationPanel: genuinely empty workflows renders a distinct empty message", () => {
    render(<AutomationPanel workflows={[]} notifications={[]} />);
    expect(screen.getByText("No workflows created yet.")).toBeInTheDocument();
  });

  it("AuditPanel: null entries renders unreachable", () => {
    render(<AuditPanel entries={null} />);
    expect(screen.getByText("Backend unreachable.")).toBeInTheDocument();
  });

  it("AuditPanel: genuinely empty entries renders a distinct empty message", () => {
    render(<AuditPanel entries={[]} />);
    expect(screen.getByText("No audited actions yet.")).toBeInTheDocument();
  });
});
