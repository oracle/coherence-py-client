/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */

package sample;

import com.tangosol.internal.net.queue.SimpleNamedMapDeque;
import com.tangosol.internal.net.queue.SimpleNamedMapQueue;
import com.tangosol.internal.net.queue.model.QueueKey;
import com.tangosol.internal.net.queue.paged.PagedNamedQueue;
import com.tangosol.net.CacheFactory;
import com.tangosol.net.NamedCache;
import com.tangosol.net.PartitionedService;

import java.io.BufferedReader;
import java.util.Objects;

// Same stock queue layout and signed IDs as the Go #461 exchange.
final class QueuePeer {
    private static void require(boolean condition) {
        if (!condition) {
            throw new AssertionError("Unexpected queue state");
        }
    }

    private static void entry(NamedCache<QueueKey, Long> cache, long id, long value) {
        int hash = QueueKey.calculateQueueHash(cache.getCacheName());
        var key = new QueueKey(hash, id);
        var strategy = ((PartitionedService) cache.getCacheService()).getKeyPartitioningStrategy();
        require(strategy.getKeyPartition(key) == strategy.getKeyPartition(hash));
        require(Objects.equals(cache.get(key), value));
    }

    private static void expired(NamedCache<QueueKey, Long> cache, long id) throws Exception {
        var key = new QueueKey(QueueKey.calculateQueueHash(cache.getCacheName()), id);
        long end = System.nanoTime() + 10_000_000_000L;
        while (cache.get(key) != null) {
            require(System.nanoTime() < end);
            Thread.sleep(25);
        }
    }

    private static void step(BufferedReader in, String command) throws Exception {
        System.out.println("QUEUE");
        require(command.equals(in.readLine()));
    }

    static void exchange(BufferedReader in) throws Exception {
        NamedCache<QueueKey, Long> fifoCache = CacheFactory.getCache("fifo");
        NamedCache<QueueKey, Long> dequeCache = CacheFactory.getCache("δ-billing");
        NamedCache<QueueKey, Long> expiryCache = CacheFactory.getCache("expiry");
        var fifo = new SimpleNamedMapQueue<Long>("fifo", fifoCache);
        var deque = new SimpleNamedMapDeque<Long>("δ-billing", dequeCache);
        var expiry = new SimpleNamedMapQueue<Long>("expiry", expiryCache);
        var bounded = new SimpleNamedMapQueue<String>("bounded", CacheFactory.getCache("bounded"));
        var records = new SimpleNamedMapQueue<Peer.Key>("records", CacheFactory.getCache("records"));
        require(records.offer(new Peer.Key("queue", 9007199254740993L)));
        var held = new SimpleNamedMapQueue<Long>("held", CacheFactory.getCache("held"));
        var life = new SimpleNamedMapQueue<Long>("life", CacheFactory.getCache("life"));
        var paged = new PagedNamedQueue<Long>("paged", CacheFactory.getCache("paged"));
        NamedCache<String, String> ordinary = CacheFactory.getCache("ordinary");
        ordinary.put("ordinary", "untouched");
        require(paged.offer(101L));
        require(fifo.append(9007199254740993L) == 0);
        require(deque.append(42L) == 0);
        require(!bounded.offer("x".repeat(8192)));
        require(bounded.offer("java"));

        step(in, "ordered");
        entry(fifoCache, 0, 9007199254740993L);
        entry(fifoCache, 1, 9007199254740995L);
        entry(dequeCache, -1, 9007199254740997L);
        entry(dequeCache, 0, 42L);
        entry(dequeCache, 1, 9007199254740999L);
        require(fifo.poll() == 9007199254740993L && fifo.peek() == 9007199254740995L);
        require(deque.peekFirst() == 9007199254740997L && deque.pollLast() == 9007199254740999L);
        require(deque.prepend(71L) != Long.MIN_VALUE);
        require(bounded.size() == 2 && bounded.poll().equals("java") && bounded.poll().equals("python"));
        require(bounded.poll() == null);
        require(new Peer.Key("queue", 9007199254740995L).equals(records.poll()));
        require(records.isEmpty());

        step(in, "short");
        entry(expiryCache, 0, 86L);
        entry(expiryCache, 1, 88L);
        entry(expiryCache, 2, 87L);
        expired(expiryCache, 0);
        entry(expiryCache, 1, 88L);
        require(expiry.peek() == 88L);

        step(in, "default");
        expired(expiryCache, 1);
        entry(expiryCache, 2, 87L);
        require(expiry.size() == 1 && expiry.peek() == 87L);

        step(in, "truncate");
        require(life.peek() == 102L);
        life.getNamedMap().truncate();

        step(in, "provision");
        var replacement = new SimpleNamedMapQueue<Long>("life", CacheFactory.getCache("life"));
        require(replacement.isEmpty() && replacement.offer(103L));

        step(in, "offered");
        require(held.size() == 1 && held.peek() == 77L);

        step(in, "polled");
        require(held.isEmpty());
        require(held.offer(78L));

        step(in, "finish");
        require(fifo.isEmpty() && deque.isEmpty() && held.size() == 1 && held.poll() == 78L);
        require(ordinary.size() == 1 && "untouched".equals(ordinary.get("ordinary")));
        require(paged.size() == 1 && paged.poll() == 101L);
        System.out.println("QUEUES VERIFIED");
    }
}
