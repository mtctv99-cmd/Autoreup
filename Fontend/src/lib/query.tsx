import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

type QueryKey = string;

type QueryStatus = 'idle' | 'loading' | 'success' | 'error';

type QueryState<T> = {
  data?: T;
  error: Error | null;
  status: QueryStatus;
  updatedAt: number;
};

type CacheEntry = {
  data?: unknown;
  error: Error | null;
  status: QueryStatus;
  updatedAt: number;
};

type QueryStore = {
  getEntry: (key: QueryKey) => CacheEntry | undefined;
  setEntry: (key: QueryKey, entry: CacheEntry) => void;
  subscribe: (key: QueryKey, listener: () => void) => () => void;
  invalidate: (key?: QueryKey) => void;
};

type QueryOptions<T> = {
  enabled?: boolean;
  staleTime?: number;
  initialData?: T;
};

type QueryResult<T> = QueryState<T> & {
  isLoading: boolean;
  isFetching: boolean;
  isSuccess: boolean;
  isError: boolean;
  refetch: () => Promise<T | undefined>;
};

const QueryContext = createContext<QueryStore | null>(null);

function createQueryStore(): QueryStore {
  const cache = new Map<QueryKey, CacheEntry>();
  const listeners = new Map<QueryKey, Set<() => void>>();

  const notify = (key: QueryKey) => {
    const group = listeners.get(key);
    if (!group) {
      return;
    }
    group.forEach((listener) => listener());
  };

  return {
    getEntry: (key) => cache.get(key),
    setEntry: (key, entry) => {
      cache.set(key, entry);
      notify(key);
    },
    subscribe: (key, listener) => {
      const group = listeners.get(key) ?? new Set<() => void>();
      group.add(listener);
      listeners.set(key, group);
      return () => {
        const current = listeners.get(key);
        if (!current) {
          return;
        }
        current.delete(listener);
        if (current.size === 0) {
          listeners.delete(key);
        }
      };
    },
    invalidate: (key) => {
      if (key) {
        cache.delete(key);
        notify(key);
        return;
      }
      const keys = Array.from(cache.keys());
      cache.clear();
      keys.forEach((entryKey) => notify(entryKey));
    },
  };
}

export const QueryProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [store] = useState(createQueryStore);

  return <QueryContext.Provider value={store}>{children}</QueryContext.Provider>;
};

function useQueryStore(): QueryStore {
  const store = useContext(QueryContext);
  if (!store) {
    throw new Error('QueryProvider is missing from the app tree.');
  }
  return store;
}

function toState<T>(entry?: CacheEntry, initialData?: T): QueryState<T> {
  if (entry) {
    return {
      data: entry.data as T | undefined,
      error: entry.error,
      status: entry.status,
      updatedAt: entry.updatedAt,
    };
  }

  if (initialData !== undefined) {
    return {
      data: initialData,
      error: null,
      status: 'success',
      updatedAt: 0,
    };
  }

  return {
    data: undefined,
    error: null,
    status: 'idle',
    updatedAt: 0,
  };
}

// eslint-disable-next-line react-refresh/only-export-components
export function useQuery<T>(
  key: QueryKey,
  queryFn: () => Promise<T>,
  options: QueryOptions<T> = {}
): QueryResult<T> {
  const store = useQueryStore();
  const { enabled = true, staleTime = 0, initialData } = options;
  const [state, setState] = useState<QueryState<T>>(() =>
    toState<T>(store.getEntry(key), initialData)
  );

  const queryFnRef = useRef(queryFn);

  useEffect(() => {
    queryFnRef.current = queryFn;
  }, [queryFn]);

  const inFlightRef = useRef<Promise<T | undefined> | null>(null);

  useEffect(() => {
    return store.subscribe(key, () => {
      setState(toState<T>(store.getEntry(key), initialData));
    });
  }, [initialData, key, store]);

  const refetch = useCallback(async () => {
    if (!enabled) {
      return undefined;
    }
    if (inFlightRef.current) {
      return inFlightRef.current;
    }

    const current = store.getEntry(key);
    store.setEntry(key, {
      data: current?.data,
      error: null,
      status: 'loading',
      updatedAt: current?.updatedAt ?? 0,
    });

    const request = queryFnRef
      .current()
      .then((data) => {
        store.setEntry(key, {
          data,
          error: null,
          status: 'success',
          updatedAt: Date.now(),
        });
        return data;
      })
      .catch((error: unknown) => {
        const resolvedError = error instanceof Error ? error : new Error(String(error));
        store.setEntry(key, {
          data: current?.data,
          error: resolvedError,
          status: 'error',
          updatedAt: current?.updatedAt ?? 0,
        });
        throw resolvedError;
      })
      .finally(() => {
        inFlightRef.current = null;
      });

    inFlightRef.current = request;
    return request;
  }, [enabled, key, store]);

  useEffect(() => {
    if (!enabled) {
      return;
    }

    const current = store.getEntry(key);
    const isStale = !current || Date.now() - current.updatedAt > staleTime;
    if (current?.status === 'loading' || !isStale) {
      return;
    }

    void refetch();
  }, [enabled, key, refetch, staleTime, store]);

  return useMemo(
    () => ({
      ...state,
      isLoading: state.status === 'loading' && state.data === undefined,
      isFetching: state.status === 'loading',
      isSuccess: state.status === 'success',
      isError: state.status === 'error',
      refetch,
    }),
    [refetch, state]
  );
}

// eslint-disable-next-line react-refresh/only-export-components
export function useInvalidateQuery(): (key?: QueryKey) => void {
  const store = useQueryStore();
  return useCallback(
    (key?: QueryKey) => {
      store.invalidate(key);
    },
    [store]
  );
}
