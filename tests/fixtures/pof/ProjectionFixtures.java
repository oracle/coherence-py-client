/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.oracle.coherence.io.json.JsonSerializer;
import com.tangosol.io.Serializer;
import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.extractor.UniversalExtractor;
import com.tangosol.util.filter.AlwaysFilter;
import com.tangosol.util.filter.MapEventFilter;
import com.tangosol.util.filter.MapEventTransformerFilter;
import com.tangosol.util.transformer.ExtractorEventTransformer;

import java.util.HexFormat;

/** Shared Python #429 and Go #222 string-length projection. */
public final class ProjectionFixtures {
    public static void main(String... args) {
        var length = new UniversalExtractor<>("length()");
        var events = new MapEventFilter<>(MapEventFilter.E_ALL, AlwaysFilter.INSTANCE());
        var selector = new MapEventTransformerFilter<>(events, new ExtractorEventTransformer<>(length));
        for (var format : new Serializer[]{new ConfigurablePofContext("coherence-pof-config.xml"), new JsonSerializer()}) {
            byte[] bytes = ExternalizableHelper.toBinary(selector, format).toByteArray();
            System.out.println("transform " + format.getName() + " " + HexFormat.of().formatHex(bytes));
        }
    }
}
