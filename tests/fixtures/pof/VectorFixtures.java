/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.oracle.coherence.ai.*;
import com.oracle.coherence.ai.distance.*;
import com.oracle.coherence.ai.index.BinaryQuantIndex;
import com.oracle.coherence.ai.search.*;
import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.extractor.*;
import com.tangosol.util.filter.AlwaysFilter;
import com.tangosol.util.filter.EqualsFilter;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.ArrayList;

/** Supplemental CE vector controls, values and independently read result frames. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class VectorFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String id, Object value) {
        var binary = ExternalizableHelper.toBinary(value, POF);
        Object copy = ExternalizableHelper.fromBinary(binary, POF);
        if ((!(value instanceof java.util.List) && copy.getClass() != value.getClass())
                || !ExternalizableHelper.toBinary(copy, POF).equals(binary)) {
            throw new AssertionError(id);
        }
        System.out.println(id + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    public static void main(String[] args) {
        var f = new Float32Vector(new float[]{1.0f, -0.5f, 0.0f});
        var b = new Int8Vector(new byte[]{1, -128, 127});
        var bits = new BitVector(new byte[]{1, -128, 127, 0, 0, 0, 0, -1, 1});
        var metadata = new LinkedHashMap<String, Object>();
        metadata.put("page", 7);
        metadata.put("title", "abc");
        var doc = new DocumentChunk("example", metadata, f);
        var get = new UniversalExtractor("vector");
        check("float", f);
        check("byte", b);
        check("bits", bits);
        check("zeroBits", new BitVector(new byte[]{0}));
        check("document", doc);
        check("plain", new DocumentChunk("plain"));
        check("empty", new DocumentChunk(""));
        check("index", new BinaryQuantIndex(get).oversamplingFactor(4));
        check("identityIndex", new BinaryQuantIndex(IdentityExtractor.INSTANCE));
        check("cosine", new SimilaritySearch(get, f, 2));
        check("inner", new SimilaritySearch(IdentityExtractor.INSTANCE, b, 25)
                .algorithm(new InnerProductDistance()).bruteForce());
        check("l2", new SimilaritySearch(get, f, 3)
                .algorithm(new L2SquaredDistance()).filter(AlwaysFilter.INSTANCE));
        check("bitSearch", new SimilaritySearch(IdentityExtractor.INSTANCE, bits, 1));
        check("alwaysBrute", new SimilaritySearch(get, f, 2).filter(AlwaysFilter.INSTANCE).bruteForce());
        check("filtered", new SimilaritySearch(get, f, 2).filter(new EqualsFilter(new UniversalExtractor("text"), "example")).bruteForce());
        check("plainFilter", new SimilaritySearch(get, f, 2).filter(new EqualsFilter(new UniversalExtractor("text"), "example")));
        check("brute", new SimilaritySearch(get, f, 2).bruteForce());
        var first = new SimpleQueryResult<>(0.0, 1, f);
        var second = new SimpleQueryResult<>(0.125, 1L, doc);
        var third = new SimpleQueryResult<>(2.0, "s", b);
        check("zero", first);
        check("fraction", second);
        check("integral", third);
        check("null", new SimpleQueryResult<>(-1.0, "s", null));
        var results = new ArrayList<>(java.util.List.of(first, second, third));
        check("results", results);
    }
}
