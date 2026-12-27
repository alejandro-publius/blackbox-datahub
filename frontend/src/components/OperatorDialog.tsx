"use client";

import { useCallback, useRef } from "react";
import { KeyRound } from "lucide-react";
import { Button } from "@/components/ui/button";
import { API_BASE_URL, ApiError } from "@/lib/api";

/** Keep the token only in this mounted dashboard. Never put it in a URL or browser storage. */
export function useOperator() {
  const dialog = useRef<HTMLDialogElement>(null);
  const token = useRef("");
  const pending = useRef<((value: string | null) => void) | null>(null);

  const authorize = useCallback(async () => {
    if (token.current) return token.current;
    if (!dialog.current || pending.current) return null;
    return new Promise<string | null>((resolve) => {
      pending.current = resolve;
      dialog.current?.showModal();
    });
  }, []);

  const errorText = useCallback((error: unknown, fallback: string) => {
    if (error instanceof ApiError && error.status === 401) token.current = "";
    return error instanceof ApiError ? error.message : fallback;
  }, []);

  const prompt = (
    <dialog
      ref={dialog}
      aria-labelledby="operator-heading"
      className="m-auto w-[min(26rem,92vw)] rounded-xl border border-zinc-700 bg-zinc-900 p-5 text-zinc-100 shadow-2xl backdrop:bg-black/70"
      onClose={() => {
        dialog.current?.querySelector("form")?.reset();
        pending.current?.(token.current || null);
        pending.current = null;
      }}
    >
      <form onSubmit={(event) => {
        event.preventDefault();
        token.current = String(new FormData(event.currentTarget).get("operator")).trim();
        dialog.current?.close();
      }}>
        <h2 id="operator-heading" className="flex items-center gap-2 text-base font-semibold">
          <KeyRound className="size-4 text-sky-400" /> Operator access
        </h2>
        <p className="mt-2 text-sm leading-relaxed text-zinc-300">
          Enter the token configured on the local API. This tab forgets it on reload.
        </p>
        <p className="mt-2 font-mono text-xs break-all text-zinc-400">{API_BASE_URL}</p>
        <label className="mt-4 block text-xs font-medium">
          Operator token
          <input
            name="operator" type="password" autoComplete="off" required
            className="mt-2 block w-full rounded-md border border-zinc-700 bg-zinc-950 px-3 py-2 text-base focus:outline-sky-400"
          />
        </label>
        <div className="mt-5 flex justify-end gap-3">
          <Button type="button" variant="ghost" onClick={() => dialog.current?.close()}>Cancel</Button>
          <Button type="submit" className="bg-sky-400 text-zinc-950 hover:bg-sky-300">Continue</Button>
        </div>
      </form>
    </dialog>
  );

  return { authorize, errorText, prompt };
}
