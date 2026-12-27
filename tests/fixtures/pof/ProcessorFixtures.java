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

/** Generate the control frames and verify the decoded types with this CE release. */
@SuppressWarnings({"unchecked", "rawtypes"})
public final class ProcessorFixtures {
    private static final ConfigurablePofContext POF = new ConfigurablePofContext(
            "tests/fixtures/pof/processor-pof-config.xml");

    private static void check(String id, Object value) {
        var binary = ExternalizableHelper.toBinary(value, POF);
        Object copy = ExternalizableHelper.fromBinary(binary, POF);
        if (copy.getClass() != value.getClass()) {
            throw new AssertionError(id);
        }
        System.out.println(id + " " + HexFormat.of().formatHex(binary.toByteArray()));
    }

    /** A test-only binding. The application version is independent of the POF schema version. */
    public static class Item implements com.tangosol.io.pof.PortableObject, com.tangosol.util.Versionable<Integer> {
        private int score;
        private int version;
        public Item() {}
        public Item(int score, int version) { this.score = score; this.version = version; }
        public int getScore() { return score; }
        public void setScore(int value) { score = value; }
        public Integer getVersionIndicator() { return version; }
        public void incrementVersion() { version++; }
        public void readExternal(com.tangosol.io.pof.PofReader reader) throws java.io.IOException {
            score = reader.readInt(0);
            version = reader.readInt(1);
        }
        public void writeExternal(com.tangosol.io.pof.PofWriter writer) throws java.io.IOException {
            writer.writeInt(0, score);
            writer.writeInt(1, version);
        }
    }

    public static void main(String[] args) {
        var identity = IdentityExtractor.INSTANCE;
        var always = AlwaysFilter.INSTANCE;
        var never = NeverFilter.INSTANCE;
        var extract = new ExtractorProcessor(identity);
        var entries = new java.util.LinkedHashMap<>();
        entries.put(1, 0L);
        entries.put(1L, false);
        check("put", new ConditionalPut(always, 1L, false));
        check("putNull", new ConditionalPut(never, null, true));
        check("putAll", new ConditionalPutAll(always, entries));
        check("remove", new ConditionalRemove(always, false));
        check("removePrevious", new ConditionalRemove(never, true));
        check("conditional", new ConditionalProcessor(never, extract));
        check("composite", new CompositeProcessor(new com.tangosol.util.InvocableMap.EntryProcessor[]{
                extract, new ConditionalPut(always, false, false)}));
        check("nop", com.tangosol.util.NullImplementation.getEntryProcessor());
        check("preload", new PreloadRequest());
        check("touch", new TouchProcessor());
        var updater = new UniversalUpdater("score");
        var manipulator = new CompositeUpdater(new UniversalExtractor("score"), updater);
        check("update", new UpdaterProcessor(updater, 0));
        check("updateNested", new UpdaterProcessor(new CompositeUpdater(
                new ChainedExtractor(new ValueExtractor[]{new UniversalExtractor("nested")}), updater), null));
        check("increment", new NumberIncrementor(manipulator, 0, false));
        check("multiply", new NumberMultiplier(manipulator, 1L, true));
        check("property", new NumberIncrementor(new PropertyManipulator("Score", false), 1, true));
        check("isProperty", new NumberMultiplier(new PropertyManipulator("Score", true), 2.5, false));
        check("incrementValue", new NumberIncrementor((com.tangosol.util.ValueManipulator) null, 1, false));
        var item = new Item(7, 1);
        check("versioned", new VersionedPut(item, false, false));
        check("insert", new VersionedPut(item, true, true));
        check("versionedAll", new VersionedPutAll(java.util.Map.of("a", item), true, false));
        check("results", new Object[]{1, 2L, null, false});
    }
}
