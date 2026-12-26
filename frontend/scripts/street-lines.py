"""Build approximate street partitions from adjacent grid labels, no raw rows exported."""
from pathlib import Path
import csv
from collections import defaultdict
import json

root = Path(__file__).resolve().parents[1]
cells = {}
with (root.parent/'01-数据/dim/sh_grid_500m.csv').open(encoding='utf-8-sig', newline='') as source:
    for row in csv.DictReader(source):
        cells[int(row['x_row']), int(row['y_row'])] = row

# Collect shared edges only within the same district. Its external boundary is
# drawn from the higher-resolution GeoJSON instead of the sampled cell mask.
edges = defaultdict(set)
for (x,y), row in cells.items():
    for neighbor, a,b in [((x+1,y),2,3),((x,y+1),1,2)]:
        other = cells.get(neighbor)
        if not other or other['xzq_name'] != row['xzq_name'] or other['jd_name']==row['jd_name']:
            continue
        def vertex(i):
            return float(row['ln'+str(i)]),float(row['la'+str(i)])
        u,v = vertex(a), vertex(b)
        edges[u].add(v)
        edges[v].add(u)

lines=[]
junctions={k for k,v in edges.items() if len(v)!=2}
for start in sorted(edges,key=lambda k:(k not in junctions,k)):
    while edges[start]:
        chain=[start]
        a=start
        while edges[a]:
            b=min(edges[a])
            edges[b].remove(a)
            edges[a].remove(b)
            chain.append(b)
            a=b
            if a in junctions or a==start:
                break
        # Smooth samples for the background only. Never change selection geometry.
        smooth=[chain[0]]
        for k in range(1,len(chain)-1):
            smooth.append([round((u+2*v+w)/4,6) for u,v,w in zip(*chain[k-1:k+2])])
        smooth.append(chain[-1])
        lines.append(smooth)
print(len(lines), 'paths,',sum(len(line) for line in lines),'vertices')
(root/'public/assets/street-lines.json').write_text(json.dumps(lines,separators=(',',':')),encoding='utf-8')
