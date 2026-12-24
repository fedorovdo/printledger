"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";

import { useI18n } from "@/lib/i18n";

type CardData = { entity: { id: number } };

// Each card is keyed by its route ID. A new key resets all form state synchronously.
export function useEntityCard<T extends CardData>(
  id: number,
  read: (id: number, signal: AbortSignal) => Promise<T>,
) {
  const { t } = useI18n();
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState<Error | "entityMismatch" | null>(null);
  const [mutationError, setMutationError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);
  const lifetime = useRef<AbortController | null>(null);

  const load = useCallback(async (signal: AbortSignal) => {
    setLoading(true);
    setLoadError(null);
    try {
      const result = await read(id, signal);
      if (signal.aborted) return;
      if (result.entity?.id !== id) {
        setLoadError("entityMismatch");
        return;
      }
      setData(result);
    } catch (error) {
      if (!signal.aborted) {
        setLoadError(error instanceof Error ? error : new Error());
      }
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [id, read]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const ready = data?.entity.id === id && !loading && loadError === null;
  const canMutate = ready && !saving;

  async function submitForm(
    event: FormEvent | null,
    action: (signal: AbortSignal) => Promise<void>,
    message: string,
  ) {
    event?.preventDefault();
    const signal = lifetime.current?.signal;
    if (!canMutate || !signal || signal.aborted) return;

    setSaving(true);
    setMutationError(null);
    setSuccess(null);
    try {
      await action(signal);
      if (signal.aborted) return;
      setSuccess(message);
      await load(signal);
    } catch (error) {
      if (!signal.aborted) {
        setMutationError(error instanceof Error ? error.message : t.error);
      }
    } finally {
      if (!signal.aborted) setSaving(false);
    }
  }

  const error = loadError === "entityMismatch" ? t.entityMismatch : loadError?.message ?? mutationError;
  return { data, loading, saving, ready, canMutate, error, success, submitForm };
}
