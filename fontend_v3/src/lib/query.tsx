import {
  createContext,
  useContext,
  useState,
  useEffect,
  useCallback,
  useRef,
  type ReactNode,
} from 'react';

/* ------------------------------------------------------------------ */
/*  Types                                                              */
/* ------------------------------------------------------------------ */

interface QueryState<T> {
  data: T | undefined;
  error: Error | undefined;
  isLoading: boolean;
}

interface StoreEntry<T> {
  data: T | undefined;
  error: Error | undefined;
  isLoading: boolean;
  lastFetch: number;
  promise?: Promise<T>;
}

interface QueryOpts {
  /** Millis before cache is considered stale (default 0 = always refetch). */
  staleTime?: number;
}

type QueryStore = Map<string, StoreEntry<unknown>>;

/* ------------------------------------------------------------------ */
/*  Context                                                           */
/* ------------------------------------------------------------------ */

const QueryCtx = createContext<{ store: QueryStore }>({ store: new Map() });

function QueryProvider({ children }: { children: ReactNode }) {
  const store = useRef<QueryStore>(new Map()).current;
  return <QueryCtx.Provider value={{ store }}>{children}</QueryCtx.Provider>;
}

/* ------------------------------------------------------------------ */
/*  useQuery                                                          */
/* ------------------------------------------------------------------ */

function useQuery<T>(
  key: string,
  fetcher: () => Promise<T>,
  opts?: QueryOpts,
): { data: T | undefined; error: Error | undefined; isLoading: boolean; refetch: () => void } {
  const { store } = useContext(QueryCtx);
  const [state, setState] = useState<QueryState<T>>(() => {
    const cached = store.get(key) as StoreEntry<T> | undefined;
    if (cached) {
      return { data: cached.data, error: cached.error, isLoading: cached.isLoading };
    }
    return { data: undefined, error: undefined, isLoading: true };
  });
  const staleTime = opts?.staleTime ?? 0;

  const doFetch = useCallback(() => {
    const cached = store.get(key) as StoreEntry<T> | undefined;

    // Fresh enough – skip fetch.
    if (cached && !cached.isLoading && Date.now() - cached.lastFetch < staleTime) {
      setState({ data: cached.data, error: cached.error, isLoading: false });
      return;
    }

    // Already in-flight – piggyback.
    if (cached?.promise) {
      cached.promise
        .then((data) => setState({ data, error: undefined, isLoading: false }))
        .catch((error) => setState({ data: undefined, error, isLoading: false }));
      return;
    }

    // Start fetch.
    const entry: StoreEntry<T> = {
      data: undefined,
      error: undefined,
      isLoading: true,
      lastFetch: 0,
    };
    store.set(key, entry as StoreEntry<unknown>);
    setState({ data: undefined, error: undefined, isLoading: true });

    const promise = fetcher()
      .then((data) => {
        store.set(key, {
          data,
          error: undefined,
          isLoading: false,
          lastFetch: Date.now(),
        } as StoreEntry<unknown>);
        setState({ data, error: undefined, isLoading: false });
        return data;
      })
      .catch((error: unknown) => {
        const err = error instanceof Error ? error : new Error(String(error));
        store.set(key, {
          data: undefined,
          error: err,
          isLoading: false,
          lastFetch: Date.now(),
        } as StoreEntry<unknown>);
        setState({ data: undefined, error: err, isLoading: false });
        throw error;
      });

    entry.promise = promise;
  }, [key, fetcher, staleTime, store]);

  useEffect(() => {
    doFetch();
  }, [doFetch]);

  const refetch = useCallback(() => {
    store.delete(key);
    doFetch();
  }, [key, store, doFetch]);

  return { data: state.data, error: state.error, isLoading: state.isLoading, refetch };
}

/* ------------------------------------------------------------------ */
/*  useInvalidateQuery                                                */
/* ------------------------------------------------------------------ */

function useInvalidateQuery(): (key: string) => void {
  const { store } = useContext(QueryCtx);
  return useCallback((key: string) => store.delete(key), [store]);
}

export { QueryProvider, useQuery, useInvalidateQuery };
