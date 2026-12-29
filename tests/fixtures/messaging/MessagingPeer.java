/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.google.protobuf.Descriptors;
import com.oracle.coherence.grpc.messages.concurrent.queue.v1.NamedQueueRequest;
import com.tangosol.internal.net.queue.SimpleNamedMapDeque;
import com.tangosol.internal.net.queue.SimpleNamedMapQueue;
import com.tangosol.internal.net.queue.paged.PagedNamedQueue;
import com.tangosol.internal.net.topic.impl.paged.model.PagedPosition;
import com.tangosol.net.Coherence;
import com.tangosol.net.NamedQueue;
import com.tangosol.net.Session;
import com.tangosol.net.topic.NamedTopic;
import com.tangosol.net.topic.Publisher;
import com.tangosol.net.topic.Subscriber;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.StringJoiner;
import java.util.concurrent.TimeUnit;

/** A native storage-side witness, independent of the Python gRPC connection. */
public final class MessagingPeer {
    public static void main(String[] args) throws Exception {
        // The S2 cache-only mappings do not include topics. Use the shipped defaults.
        System.setProperty("coherence.cacheconfig", "coherence-cache-config.xml");
        try (Coherence coherence = Coherence.clusterMember()) {
            coherence.start().get(45, TimeUnit.SECONDS);
            var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            System.out.println("INTEROP READY");
            String line;
            while ((line = input.readLine()) != null && !line.equals("stop")) {
                String[] fields = line.split(" ");
                System.out.println("INTEROP OK " + execute(coherence.getSession(), fields[0], fields[1]));
            }
        }
    }

    private static String schema(Descriptors.Descriptor descriptor) {
        return Base64.getEncoder().encodeToString(descriptor.getFile().toProto().toByteArray());
    }

    private static String execute(Session session, String op, String name) throws Exception {
        switch (op) {
            case "schema":
                if (name.equals("queue")) {
                    return schema(NamedQueueRequest.getDescriptor());
                }
                // 14.1.2 has no TopicService descriptor.
                try {
                    Class<?> type = Class.forName("com.oracle.coherence.grpc.messages.topic.v1.TopicServiceRequest");
                    return schema((Descriptors.Descriptor) type.getMethod("getDescriptor").invoke(null));
                } catch (ClassNotFoundException e) {
                    return "absent";
                }
            case "Queue":
                return exchange(new SimpleNamedMapQueue<String>(name, session.getCache(name)));
            case "PagedQueue":
                return exchange(new PagedNamedQueue<String>(name, session.getCache(name)));
            case "Deque":
                var deque = new SimpleNamedMapDeque<String>(name, session.getCache(name));
                check("left".equals(deque.pollFirst()) && "right".equals(deque.pollLast()) && deque.isEmpty());
                check(deque.offerFirst("front") && deque.offerLast("back"));
                return "deque";
            default:
                return topic(session.getTopic(name), op);
        }
    }

    private static String exchange(NamedQueue<String> queue) {
        check("first".equals(queue.peek()) && "first".equals(queue.poll()));
        check("second".equals(queue.poll()) && queue.isEmpty());
        check(queue.offer("one") && queue.offer("two"));
        return "fifo";
    }

    private static String topic(NamedTopic<String> topic, String op) throws Exception {
        switch (op) {
            case "group":
                topic.ensureSubscriberGroup("java");
                return "ready";
            case "consume":
                try (Subscriber<String> sub = topic.createSubscriber(Subscriber.inGroup("java"))) {
                    StringJoiner positions = new StringJoiner(" ");
                    for (String expected : new String[]{"first", "second"}) {
                        var element = sub.receive().get(15, TimeUnit.SECONDS);
                        check(expected.equals(element.getValue()) && element.getChannel() == 0);
                        check(element.commitAsync().get(15, TimeUnit.SECONDS).isSuccess());
                        positions.add(position((PagedPosition) element.getPosition()));
                    }
                    return positions.toString();
                }
            case "publish":
                try (Publisher<String> pub = topic.createPublisher(Publisher.OrderBy.id(0))) {
                    StringJoiner positions = new StringJoiner(" ");
                    for (String value : new String[]{"one", "two"}) {
                        var status = pub.publish(value).get(15, TimeUnit.SECONDS);
                        check(status.getChannel() == 0);
                        positions.add(position((PagedPosition) status.getPosition()));
                    }
                    return positions.toString();
                }
            case "remaining":
                return Integer.toString(topic.getRemainingMessages("python"));
            default:
                throw new IllegalArgumentException(op);
        }
    }

    private static String position(PagedPosition position) {
        return position.getPage() + "/" + position.getOffset();
    }

    private static void check(boolean condition) {
        if (!condition) {
            throw new AssertionError("Unexpected Java messaging result");
        }
    }
}
