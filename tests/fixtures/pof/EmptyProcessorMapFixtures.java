/*
 * Copyright (c) 2026, Oracle and/or its affiliates.
 * Licensed under the Universal Permissive License v 1.0 as shown at
 * https://oss.oracle.com/licenses/upl.
 */
package grpc.client.interop;

import com.oracle.coherence.io.json.JsonSerializer;
import com.tangosol.io.Serializer;
import com.tangosol.io.pof.ConfigurablePofContext;
import com.tangosol.util.*;
import com.tangosol.util.extractor.IdentityExtractor;
import com.tangosol.util.filter.*;
import com.tangosol.util.processor.*;
import java.util.*;

/** Empty processor operands are maps, independently of the outer invocation selector. */
@SuppressWarnings({"rawtypes", "unchecked"})
public class EmptyProcessorMapFixtures {
    private static class ReadOnlyEntry extends SimpleMapEntry {
        ReadOnlyEntry(Object value) { super("one", value); }
        public Object setValue(Object value) { throw new AssertionError("unexpected write"); }
        public void setValue(Object value, boolean synthetic) { throw new AssertionError("unexpected write"); }
        public void remove(boolean synthetic) { throw new AssertionError("unexpected remove"); }
    }

    public static void main(String[] args) {
        Map<String, InvocableMap.EntryProcessor> cases = new LinkedHashMap<>();
        var conditional = new ConditionalPutAll(AlwaysFilter.INSTANCE, new HashMap());
        var versioned = new VersionedPutAll(new HashMap(), true, true);
        cases.put("conditional", conditional);
        cases.put("conditionalNever", new ConditionalPutAll(NeverFilter.INSTANCE, new HashMap()));
        for (boolean insert : new boolean[]{false, true}) for (boolean current : new boolean[]{false, true}) {
            cases.put("versioned" + (insert ? "1" : "0") + (current ? "1" : "0"),
                new VersionedPutAll(new HashMap(), insert, current));
        }
        cases.put("conditionalComposite", new CompositeProcessor(new InvocableMap.EntryProcessor[]{conditional,
            new ExtractorProcessor(IdentityExtractor.INSTANCE)}));
        cases.put("versionedComposite", new CompositeProcessor(new InvocableMap.EntryProcessor[]{versioned,
            new ExtractorProcessor(IdentityExtractor.INSTANCE)}));
        cases.put("conditionalPriority", new PriorityProcessor(conditional));
        cases.put("versionedPriority", new PriorityProcessor(versioned));
        Serializer[] codecs = {new JsonSerializer(), new ConfigurablePofContext("coherence-pof-config.xml")};
        for (var row : cases.entrySet()) {
            StringBuilder line = new StringBuilder(row.getKey());
            for (Serializer codec : codecs) {
                Binary wire = ExternalizableHelper.toBinary(row.getValue(), codec);
                InvocableMap.EntryProcessor restored = ExternalizableHelper.fromBinary(wire, codec);
                for (Object value : Arrays.asList(7, null, false, "")) {
                    ReadOnlyEntry entry = new ReadOnlyEntry(value);
                    Object expected = row.getKey().endsWith("Composite") ? new Object[]{null, value} : null;
                    Object actual = restored.process(entry);
                    if (!Objects.deepEquals(expected, actual) || !Objects.equals(entry.getValue(), value)) {
                        throw new AssertionError(row.getKey());
                    }
                }
                line.append('\t').append(HexFormat.of().formatHex(wire.toByteArray()));
            }
            System.out.println(line);
        }
    }
}
