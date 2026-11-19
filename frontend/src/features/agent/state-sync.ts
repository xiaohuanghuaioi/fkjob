import type { QueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api';
import type { Dashboard, Mode, StateUpdate, Transcript } from '../../../shared/types';
import { applyState, patchTranscript } from './state-cache';

// Serialize replay and live updates; cancel obsolete reads before applying newer state.
export function createStateSync(client: QueryClient, mode: Mode) {
  let chain = Promise.resolve();
  let disposed = false;
  let pending: Promise<void> | undefined;
  const history: StateUpdate[] = [];
  const key = ['dashboard', mode];
  const commit = async (data: StateUpdate) => {
    if (
      !data.reset &&
      data.cursor <= (client.getQueryData<Dashboard>(key)?.syncCursor ?? 0)
    )
      return;
    await Promise.all([
      client.cancelQueries({ queryKey: key, exact: true }),
      client.cancelQueries({
        queryKey: ['conversation'],
        predicate: query => query.state.data !== undefined,
      }),
    ]);
    if (disposed) return;
    if (data.reset) {
      await client.invalidateQueries({ queryKey: key, exact: true });
      await client.invalidateQueries({ queryKey: ['conversation'] });
    } else if (!applyState(client, mode, data)) {
      throw new Error('状态序号不连续');
    } else {
      history.push(data);
      if (history.length > 100) history.shift();
    }
  };
  const catchUp = () => {
    if (pending) return pending;
    pending = (async () => {
      let more = true;
      while (more && !disposed) {
        const after = client.getQueryData<Dashboard>(key)?.syncCursor ?? 0;
        const data = await api<StateUpdate>('/sync?after=' + after);
        await commit(data);
        more = !!data.more && !data.reset;
      }
    })().finally(() => {
      pending = undefined;
    });
    return pending;
  };
  return {
    async projectTranscript(value: Transcript): Promise<Transcript | null> {
      let result: Transcript | null = value;
      const target = client.getQueryData<Dashboard>(key)?.syncCursor ?? 0;
      if ((value.syncCursor ?? target) >= target) return result;
      const buffered = history.filter(
        frame => frame.cursor > (value.syncCursor ?? target),
      );
      if (buffered.length && buffered[0].from <= (value.syncCursor ?? target)) {
        for (const frame of buffered)
          if (result) result = patchTranscript(result, frame);
        return result;
      }
      // Only a very slow initial read can fall behind the bounded in-memory buffer.
      let more = true;
      while (result && more) {
        const frame = await api<StateUpdate>(
          '/sync?after=' + (result.syncCursor ?? target),
        );
        if (frame.reset) return api<Transcript>('/conversations/' + value.id);
        result = patchTranscript(result, frame);
        more = !!frame.more;
      }
      return result;
    },
    start() {
      disposed = false;
    },
    dispose() {
      disposed = true;
    },
    receive(data: StateUpdate) {
      chain = chain
        .then(() => commit(data))
        .catch(() => catchUp())
        .catch(() => undefined);
      return chain;
    },
    catchUp() {
      chain = chain.then(catchUp).catch(() => undefined);
      return chain;
    },
  };
}
