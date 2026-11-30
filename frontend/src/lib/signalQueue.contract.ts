// Compile-time contract for the Signals queue UI. This file is intentionally
// not imported at runtime; `tsc --noEmit` proves the API/types/component wiring.
import type { ComponentType } from "react";
import { api } from "./api";
import type {
  SignalApprovalResult,
  SignalQueueResponse,
  SignalQueueRow,
} from "./types";
import SignalQueuePanel from "@/components/SignalQueuePanel";

type Assert<T extends true> = T;
type _RowHasServerScore = Assert<
  SignalQueueRow["effective_score"] extends number ? true : false
>;
type _ResponseHasRows = Assert<
  SignalQueueResponse["rows"] extends SignalQueueRow[] ? true : false
>;

if (false) {
  const queue: Promise<SignalQueueResponse> = api.signalQueue(100);
  const rejection: Promise<SignalApprovalResult> = api.decideSignal("signal-1", false);
  const Panel: ComponentType<{ intervalSec?: number }> = SignalQueuePanel;
  void queue;
  void rejection;
  void Panel;
}
