import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import "@testing-library/jest-dom/vitest";

// Testing Library's auto-cleanup relies on detecting global test hooks;
// this config doesn't enable vitest's `globals`, so it's registered
// explicitly instead -- otherwise each render() leaks into the next
// test's document.body and queries start matching duplicates.
afterEach(cleanup);
