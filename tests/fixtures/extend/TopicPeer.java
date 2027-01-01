/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */

package sample;

import com.tangosol.net.CacheFactory;
import com.tangosol.net.topic.NamedTopic;
import com.tangosol.net.topic.Publisher;
import com.tangosol.net.topic.Subscriber;

import java.util.concurrent.TimeUnit;

// Same durable groups, ordering and wide Long values as the Go #460 exchange.
final class TopicPeer {
    static void seed() throws Exception {
        var factory = CacheFactory.getConfigurableCacheFactory();
        NamedTopic<Long> input = factory.ensureTopic("from-java");
        input.ensureSubscriberGroup("python");
        try (Publisher<Long> publisher = input.createPublisher(Publisher.OrderBy.id(1))) {
            publisher.publish(9007199254740997L).get(10, TimeUnit.SECONDS);
        }
        NamedTopic<Long> output = factory.ensureTopic("from-python");
        output.ensureSubscriberGroup("java");
    }

    static void verify() throws Exception {
        var factory = CacheFactory.getConfigurableCacheFactory();
        NamedTopic<Long> input = factory.ensureTopic("from-java");
        NamedTopic<Long> output = factory.ensureTopic("from-python");
        if (input.getRemainingMessages("python") != 0 || output.getRemainingMessages("java") != 2) {
            throw new AssertionError("Unexpected durable positions");
        }
        try (Subscriber<Long> sub = output.createSubscriber(Subscriber.inGroup("java"))) {
            for (long expected : new long[]{9007199254740993L, 9007199254740995L}) {
                var row = sub.receive().get(10, TimeUnit.SECONDS);
                if (row.getChannel() != 1 || !Long.valueOf(expected).equals(row.getValue())
                        || !row.commit().isSuccess()) {
                    throw new AssertionError("Unexpected Python publication or commit");
                }
            }
        }
        if (output.getRemainingMessages("java") != 0) {
            throw new AssertionError("Java commit did not advance the group");
        }
    }
}
