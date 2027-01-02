// Copyright (c) 2027 Oracle and/or its affiliates.
// Licensed under the Universal Permissive License v 1.0 as shown at
// https://oss.oracle.com/licenses/upl.
// Isolated observation only. No client or service registrations.
import com.tangosol.net.*;
import com.tangosol.coherence.component.util.SafeService;
import com.tangosol.coherence.component.util.daemon.queueProcessor.service.grid.partitionedService.PartitionedCache;
import com.tangosol.io.pof.PofContext;
import java.io.*;
import java.net.JarURLConnection;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.TimeUnit;

public final class CapabilityPeer {
    static void check(boolean ok, String what) {
        if (!ok) throw new AssertionError(what);
    }
    static void emit(String row) {
        System.out.println("PY601\t"+row);
        System.out.flush();
    }
    static final List<String> KEYS=List.of("ordered-query-page-version",
            "bulk-put-expiry-version","put-if-absent-expiry-version","continuous-aggregation-version");
    static final Map<String,Object> services=new HashMap<>();

    static void providers() throws Exception {
        var loader=CapabilityPeer.class.getClassLoader();
        for(String k: Files.readAllLines(Path.of("inventory.txt"))) {
            var entries=loader.getResources(k);
            while(entries.hasMoreElements()) {
                var url=entries.nextElement();
                var jar=(JarURLConnection)url.openConnection();
                try(var in=url.openStream()) {
                    String hash=HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(in.readAllBytes()));
                    emit("ORIGIN\t"+k+"\t"+Path.of(jar.getJarFileURL().toURI()).toRealPath()+"\t"+jar.getEntryName()+"\t"+hash);
                }
            }
        }
    }
    static void observe(ConfigurableCacheFactory factory,String name,String role) throws Exception {
        check(name.matches("(java|pof)-py601-[0-9a-z-]+"),"cache");
        NamedCache<?,?> cache=factory.ensureCache(name,CapabilityPeer.class.getClassLoader());
        DistributedCacheService service=(DistributedCacheService)cache.getCacheService();
        boolean pof=name.startsWith("pof-");
        String format=pof?"pof":"java";
        check(service.getInfo().getServiceName().equals(pof?"Proof601POF":"Proof601Java"),"cache service");
        check(service.isLocalStorageEnabled()==!role.equals("proxy"),"role");
        var serializer=service.getSerializer();
        check(serializer.getName().equals(format),"serializer name");
        check(serializer.getClass().getName().equals(pof?"com.tangosol.io.pof.ConfigurablePofContext":"com.tangosol.io.DefaultSerializer"),"serializer class");
        if(pof) check(((PofContext)serializer).getClass(236).getName().equals("com.tangosol.internal.net.QueryPageAggregator"),"type 236");
        PartitionedCache raw=(PartitionedCache)((SafeService)service).getService();
        check(services.computeIfAbsent(format,k->raw)==raw,"service replaced");
        var cluster=CacheFactory.getCluster();
        var local=cluster.getLocalMember();
        boolean initial=name.endsWith("-bootstrap");
        long end=System.nanoTime()+TimeUnit.SECONDS.toNanos(65);
        do {
            var owners=new ArrayList<Member>(service.getOwnershipEnabledMembers());
            owners.sort(Comparator.comparingInt(Member::getId));
            var members=raw.getServiceMemberSet();
            int sum=0;
            boolean valid=cluster.getMemberSet().size()==3 && owners.size()==2 &&
                    owners.contains(local)==service.isLocalStorageEnabled() && service.getPartitionCount()==31 &&
                    raw.isRunning() && raw.isAcceptingClients() && !raw.isSuspended();
            var proof=new StringBuilder();
            var assignments=new HashMap<Integer,Integer>();
            for(Member m:owners) {
                int id=m.getId();
                Map<?,?> config=members.getMemberConfigMap(id);
                int count=service.getOwnedPartitions(m).cardinality();
                long joined=members.getServiceJoinTime(id);
                valid &= count>0 && joined>0 && members.isServiceJoined(id);
                proof.append("\t").append(id).append(",").append(m.getUid()).append(",").append(joined).append(",").append(count);
                for(String key:KEYS) {
                    Object marker=config==null?null:config.get(key);
                    valid &= marker instanceof Integer && Integer.valueOf(1).equals(marker);
                    proof.append(",").append(marker instanceof Integer?"Integer:":"other:").append(marker);
                }
                assignments.put(id,0);
                sum+=count;
            }
            for(int k=0;k<31 && valid;k++) {
                Member m=service.getPartitionOwner(k);
                if(m==null || !assignments.containsKey(m.getId()) || raw.getPartitionConfig(k)==null ||
                        raw.getPartitionConfig(k).getPrimaryOwner()!=m.getId()) {valid=false; break;}
                assignments.merge(m.getId(),1,Integer::sum);
            }
            for(Member m:owners) valid &= assignments.get(m.getId())==service.getOwnedPartitions(m).cardinality();
            if(valid && sum==31 && service.getOwnedPartitions(local).cardinality()==assignments.getOrDefault(local.getId(),0)) {
                emit("OWNERS\t"+name+"\t"+role+"\t"+local.getId()+"\t"+format+"\t"+raw.getCapabilityEpoch()+proof);
                return;
            }
            if(!initial) break;
            Thread.sleep(100);
        } while(System.nanoTime()<end);
        throw new AssertionError("missing ownership or service metadata");
    }
    public static void main(String[] args) throws Exception {
        check(Runtime.version().feature()==21,"JDK 21");
        String role=System.getProperty("coherence.member");
        check(List.of("storage-a","storage-b","proxy").contains(role),"member");
        providers();
        try(Coherence c=Coherence.clusterMember()) {
            c.start().get(75,TimeUnit.SECONDS);
            var factory=CacheFactory.getCacheFactoryBuilder().getConfigurableCacheFactory(CapabilityPeer.class.getClassLoader());
            for(String store:List.of("pof","java")) factory.ensureCache(store+"-py601-bootstrap",CapabilityPeer.class.getClassLoader());
            var local=CacheFactory.getCluster().getLocalMember();
            emit("READY\t"+role+"\t"+local.getId()+"\t"+local.getUid()+"\t"+HexFormat.of().formatHex(local.getUuid().toByteArray()));
            try(var in=new BufferedReader(new InputStreamReader(System.in))) {
                for(String cmd;(cmd=in.readLine())!=null;) {
                    if(cmd.equals("stop")) {emit("STOP\t"+role);return;}
                    if (cmd.startsWith("get ")) {
                        String[] parts=cmd.split(" ",4);
                        NamedCache<?,?> cache=factory.ensureCache(parts[1],CapabilityPeer.class.getClassLoader());
                        Object value=cache.get(parts[2]);
                        boolean present=cache.containsKey(parts[2]);
                        String actual=!present?"absent":value==null?"null":value instanceof Number?
                            Long.toString(((Number)value).longValue()):value.toString();
                        check(actual.equals(parts[3]),"storage readback "+cmd+" actual "+actual);
                        emit("VALUE\t"+role+"\t"+cmd+"\t"+actual);
                    } else observe(factory,cmd,role);
                }
            }
            throw new EOFException("missing stop");
        } finally {CacheFactory.shutdown();}
    }
}
