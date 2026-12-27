/*
 * Copyright (c) 2026 Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.ExternalizableHelper;
import com.tangosol.util.ValueExtractor;
import com.tangosol.util.extractor.*;
import com.tangosol.util.filter.*;
import com.tangosol.util.processor.*;
import java.util.HexFormat;
import java.util.LinkedHashSet;
import java.util.List;

/** Generate the control frames and verify the decoded types with this CE release. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class QueryFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext("coherence-pof-config.xml");

    private static void check(String id, Object value) {
        var binary = ExternalizableHelper.toBinary(value, POF);
        Object copy = ExternalizableHelper.fromBinary(binary, POF);
        if (value instanceof List ? !value.equals(copy) : copy.getClass() != value.getClass()) {
            throw new AssertionError(id);
        }
        System.out.println(id + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    public static void main(String[] args) {
        var identity = IdentityExtractor.INSTANCE;
        var values = new LinkedHashSet<>(List.of(0, 1L));
        check("contains", new ContainsFilter(identity, 1L));
        check("containsNull", new ContainsFilter(identity, null));
        check("containsAll", new ContainsAllFilter(identity, values));
        check("containsAny", new ContainsAnyFilter(identity, values));
        check("emptyAll", new ContainsAllFilter(identity, new LinkedHashSet<>()));
        check("emptyAny", new ContainsAnyFilter(identity, new LinkedHashSet<>()));
        check("likeDefault", new LikeFilter(identity, "A%"));
        check("likeZero", new LikeFilter(identity, "A%", '0', false));
        check("likeCase", new LikeFilter(identity, "a%", (char) 0, true));
        check("likeEscape", new LikeFilter(identity, "a!_%", '!', true));
        check("likeUnicode", new LikeFilter(identity, "a£_%", '£', false));
        check("likeMax", new LikeFilter(identity, "a%", (char) 65535, false));
        check("likeSmall", new LikeFilter(identity, "a%", (char) 1, false));
        check("regex", new RegexFilter(identity, "A.*"));
        var multi = new MultiExtractor(new ValueExtractor[]{new UniversalExtractor("owner"), new UniversalExtractor("balance")});
        check("multi", multi);
        check("extractMulti", new ExtractorProcessor(multi));
        check("projection", new MultiExtractor(new ValueExtractor[]{identity, new UniversalExtractor("length()")}).extract("Ada"));
        check("nested", new AndFilter(new ContainsFilter(multi, 42L), new RegexFilter(new UniversalExtractor("owner"), "A.*")));
    }
}
