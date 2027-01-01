/*
 * Copyright (c) 2027 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */

package sample;

import com.tangosol.io.pof.PofContext;
import com.tangosol.net.CacheFactory;
import com.tangosol.net.NamedCache;
import com.tangosol.net.PartitionedService;

import java.io.BufferedReader;
import java.io.InputStreamReader;

// Independent storage witness for the installed dual-transport consumer.
final class ConsumerPeer {
    private static void require(boolean condition, String message) {
        if (!condition) {
            throw new AssertionError(message);
        }
    }

    static void exchange(NamedCache<Object, Object> parcels, Peer.Key key, Parcel original) throws Exception {
        var service = (PartitionedService) parcels.getCacheService();
        require(service.getSerializer() instanceof PofContext && service.getOwnershipEnabledMembers().size() == 1
                && CacheFactory.getCluster().getMemberSet().size() == 1, "Expected one POF storage member");
        NamedCache<String, String> text = CacheFactory.getCache("shared-text");
        text.put("hello", "java");
        NamedCache<Peer.Associated, Long> related = CacheFactory.getCache("shared-associated");
        related.put(new Peer.Associated("north", 100L), 71L);
        System.out.println("READY");
        var input = new BufferedReader(new InputStreamReader(System.in));
        require("updated".equals(input.readLine()), "No consumer verification request");
        require(text.size() == 1 && "final".equals(text.get("hello")), "Default JSON exchange");
        var updated = (Parcel) parcels.get(key);
        require(parcels.size() == 3 && parcels.containsKey("nullable") && parcels.get("nullable") == null
                && Integer.valueOf(0).equals(parcels.get("zero")), "Presence and nulls");
        require("updated".equals(updated.name) && updated.weight == 29 && updated.number == original.number
                && updated.insured && original.department.equals(updated.department)
                && original.tracking.equals(updated.tracking) && original.destination.equals(updated.destination),
                "Lost inherited or nested POF data");
        require(related.size() == 2 && Long.valueOf(73).equals(related.get(new Peer.Associated("north", 100L)))
                && Long.valueOf(79).equals(related.get(new Peer.Associated("north", 200L))), "Associated identities");
        require(Integer.valueOf(78).equals(CacheFactory.getCache("routes").get("lost")), "Unconfirmed write replay");
        var widths = CacheFactory.getCache("shared-widths");
        require(widths.size() == 2 && "int".equals(widths.get(42)) && "long".equals(widths.get(42L)), "Key widths");
        for (String name : new String[]{"from-extend", "from-grpc"}) {
            var rows = CacheFactory.getCache(name);
            require(rows.size() == 2 && Long.valueOf(9007199254740993L).equals(rows.get("wide"))
                    && Long.valueOf(2).equals(rows.get("small")), name);
        }
        System.out.println("VERIFIED");
    }
}
