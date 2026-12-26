import json, time, base64, lzma

def main(inputs,job):
    books,items,order=json.loads(lzma.decompress(base64.b85decode(inputs['library'])))
    now=int(time.time()*1000)
    cards=[]
    for day in range(now//86400000-1,now//86400000+6):
        quote,index=items[order[day%len(order)]]
        book,author=books[index]
        cards.append(dict(day=day,quote=quote,book=book,author=author))
    card={'type':'object','properties':{'day':{'type':'integer'},'quote':{'type':'string'},'book':{'type':'string'},'author':{'type':'string'}}}
    schema={'type':'object','properties':{'observedAt':{'type':'integer'},'cards':{'type':'array','items':card}}}
    job.feed.publish('agent.kindle-daily',{'observedAt':now,'cards':cards},expected_interval_seconds=86400,schema=schema)
    return len(items)
