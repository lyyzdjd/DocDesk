using System;
using System.IO;
using System.Drawing;
using System.Diagnostics;
using System.Windows.Forms;
using System.Text;
using System.Collections.Generic;
using System.Web.Script.Serialization;
using System.Linq;

public partial class Desk : Form {
    static string root = Environment.GetEnvironmentVariable("DOCDESK_HOME") ?? AppDomain.CurrentDomain.BaseDirectory;
    static string tools = Path.Combine(root,"app");
    static string version = File.ReadAllText(Path.Combine(root,"VERSION")).Trim();
    static string[] engines = {"native","auto","markitdown","docling","mineru"};
    static Color ink=Color.FromArgb(23,47,65), muted=Color.FromArgb(76,100,116), teal=Color.FromArgb(0,119,103);
    readonly List<string> paths=new List<string>();
    readonly JavaScriptSerializer json=new JavaScriptSerializer();
    Panel box;
    ListBox inputs;
    TextBox destination, log;
    ComboBox engine, ocr, parallel;
    CheckBox reuse,cpu,download;
    ProgressBar bar;
    Panel filePanel;
    readonly List<FileRow> rows=new List<FileRow>();
    Label status, count, info;
    Button run, open, preview;
    Process worker;
    string job, stop, output, test;
    bool complete, failed;
    StringBuilder errors=new StringBuilder();
    class FileRow {
        public Panel host;
        public Label name, state;
        public ProgressBar bar;
    }
    int Workers(){
        switch(parallel.SelectedIndex){
            case 1: return 1;case 2: return 2;case 3: return 3;case 4: return 4;
            case 5: return 6;case 6: return 8;default: return 3;
        }
    }
    static int Num(object v){try{return Convert.ToInt32(v);}catch{return 0;}}
    static System.Collections.IList AsList(object v){return v as System.Collections.IList;}
    void HideRows(){foreach(var row in rows)row.host.Visible=false;}
    void SetRows(int n){
        Color bg=Color.FromArgb(243,247,249);
        while(rows.Count<n){
            int i=rows.Count;
            var row=new FileRow();
            row.host=Add(filePanel,new Panel{BackColor=bg},0,i*25,770,24);
            row.name=Add(row.host,new Label{Text="",Font=Face(8.5f),ForeColor=ink,TextAlign=ContentAlignment.MiddleLeft,AutoEllipsis=true,UseMnemonic=false},2,1,300,22);
            row.bar=Add(row.host,new ProgressBar{Maximum=100,Minimum=0,Style=ProgressBarStyle.Continuous},306,4,220,15);
            row.state=Add(row.host,new Label{Text="",Font=Face(8.5f),ForeColor=muted,TextAlign=ContentAlignment.MiddleLeft,AutoEllipsis=true,UseMnemonic=false},532,1,234,22);
            row.host.Visible=false;rows.Add(row);
        }
        while(rows.Count>n){
            var row=rows[rows.Count-1];rows.RemoveAt(rows.Count-1);filePanel.Controls.Remove(row.host);row.host.Dispose();
        }
        filePanel.Height=Math.Max(1,n)*25;
        log.Top=filePanel.Bottom+8;
        open.Top=preview.Top=run.Top=log.Bottom+12;
        ClientSize=new Size(820,open.Bottom+25);
    }
    void ShowActive(Dictionary<string,object> m){
        HideRows();
        if(!m.ContainsKey("active")||m["active"]==null)return;
        var active=AsList(m["active"]);if(active==null)return;int shown=0;
        foreach(object item in active){
            if(shown>=rows.Count)break;
            var a=(Dictionary<string,object>)item;var row=rows[shown++];
            row.host.Visible=true;row.name.Text=(string)a["name"];
            int page=Num(a["page"]),pages=Num(a["pages"]);string stage=(string)a["stage"];
            if(pages>0){
                row.bar.Style=ProgressBarStyle.Continuous;
                row.bar.Value=Math.Max(0,Math.Min(100,(int)(100.0*Math.Min(page,pages)/pages)));
                row.state.Text="第 "+page+" / "+pages+" 页"+((stage==null||stage==""||stage=="读取")?"":"  ·  "+stage);
            }else{
                row.bar.Style=ProgressBarStyle.Marquee;
                row.state.Text=stage;
            }
        }
    }
    static string Python(){return Environment.GetEnvironmentVariable("DOCDESK_PYTHON");}
    static Font Face(float pt,bool bold=false){return new Font("Microsoft YaHei UI",pt,bold?FontStyle.Bold:FontStyle.Regular);}
    static T Add<T>(Control parent,T c,int x,int y,int w,int h) where T:Control{
        c.SetBounds(x,y,w,h);parent.Controls.Add(c);return c;
    }
    Label Title(Control panel,string text,int x,int y,int w,int h,float size,Color color,bool bold=false){
        return Add(panel,new Label{Text=text,Font=Face(size,bold),ForeColor=color,TextAlign=ContentAlignment.MiddleLeft,AutoEllipsis=true,UseMnemonic=false},x,y,w,h);
    }
    Button Btn(Control panel,string text,int x,int y,int w,Action act,bool primary=false){
        var b=Add(panel,new Button{Text=text,BackColor=primary?teal:Color.White,ForeColor=primary?Color.White:ink,
            Cursor=Cursors.Hand,FlatStyle=FlatStyle.Flat,Font=Face(9,true)},x,y,w,35);
        b.FlatAppearance.BorderColor=primary?teal:Color.FromArgb(195,210,217);
        b.Click+=(s,e)=>act();return b;
    }
    void AddPaths(string[] files){
        foreach(string path in files)if(!paths.Contains(path,StringComparer.OrdinalIgnoreCase))paths.Add(path);
        inputs.Items.Clear();inputs.Items.AddRange(paths.ToArray());count.Text=paths.Count==0?"也可以将文件或文件夹拖到窗口":"已选 "+paths.Count+" 项，文件夹将包含子目录";
    }
    void PickFiles(){
        using(var d=new OpenFileDialog{Multiselect=true,Title="选择本地文档",Filter="支持的文件|*.docx;*.xlsx;*.pptx;*.pdf;*.png;*.jpg;*.jpeg;*.tif;*.tiff;*.bmp;*.webp;*.md;*.txt;*.csv;*.tsv;*.html;*.htm;*.json|所有文件|*.*"})
        if(d.ShowDialog()==DialogResult.OK)AddPaths(d.FileNames);
    }
    void PickFolder(bool dest){
        using(var d=new FolderBrowserDialog{Description=dest?"选择保存位置，每次解析都会新建独立目录":"选择文档文件夹，将递归查找文档",ShowNewFolderButton=dest})
        if(d.ShowDialog()==DialogResult.OK){if(dest)destination.Text=d.SelectedPath;else AddPaths(new[]{d.SelectedPath});}
    }
    void OpenFile(string path){
        try {Process.Start(new ProcessStartInfo(path){UseShellExecute=true});}
        catch(Exception ex){MessageBox.Show(ex.Message);}
    }
    void Explain(){
        info.Text= engine.SelectedIndex==0 ? "离线读取 Office、PDF、图片和文本。扫描页使用 Windows OCR。" :
            engine.SelectedIndex==1 ? "按内容选择引擎，质量不足时自动比较结果。指定 OCR 模式后，PDF 和图片使用基础版。" :
            "仅使用指定引擎。可在「环境与存储」中检查依赖、补齐模型并执行样例解析。";
        ocr.Enabled=engine.SelectedIndex<2;
        cpu.Enabled=download.Enabled=engine.SelectedIndex!=0;
    }
    Desk(string[] args){
        Text="DocDesk "+version+"  ·  本地文档解析"; Font=Face(9.5f); BackColor=Color.FromArgb(243,247,249); ForeColor=ink;
        AutoScaleDimensions=new SizeF(96,96);AutoScaleMode=AutoScaleMode.Dpi;
        ClientSize=new Size(820,775);FormBorderStyle=FormBorderStyle.FixedSingle;MaximizeBox=false;
        StartPosition=FormStartPosition.CenterScreen;AllowDrop=true;
        var top=Add(this,new Panel{BackColor=ink},0,0,820,72);
        Icon=new Icon(Path.Combine(root,"assets","DocDesk.ico"),32,32);
        Add(top,new PictureBox{Image=Image.FromFile(Path.Combine(root,"assets","mark.png")),SizeMode=PictureBoxSizeMode.Zoom},21,13,46,46);
        Title(top,"DocDesk",79,9,154,52,20,Color.White,true);
        Title(top,"本地文档解析   /   "+version,236,15,264,43,12,Color.FromArgb(182,221,224),true);
        var toolsButton=Btn(top,"环境与存储",655,18,141,()=>{if(worker==null)Manage();});
        toolsButton.BackColor=Color.FromArgb(38,68,86);toolsButton.ForeColor=Color.White;
        toolsButton.FlatAppearance.BorderColor=Color.FromArgb(79,112,131);
        toolsButton.Name="tools";
        box=Add(this,new Panel{BackColor=Color.White},24,89,772,352);
        Title(box,"待解析文件",18,11,129,36,11,ink,true);
        count=Title(box,"",142,12,280,34,9,muted);
        Btn(box,"添加文件",436,12,102,PickFiles);
        Btn(box,"添加文件夹",548,12,112,()=>PickFolder(false));
        Btn(box,"清空",670,12,84,()=>{paths.Clear();AddPaths(new string[0]);});
        inputs=Add(box,new ListBox{HorizontalScrollbar=true,BorderStyle=BorderStyle.FixedSingle,IntegralHeight=false,SelectionMode=SelectionMode.MultiExtended,ForeColor=ink,BackColor=Color.FromArgb(249,251,252)},19,61,734,98);
        inputs.KeyDown+=(s,e)=>{if(e.KeyCode==Keys.Delete){foreach(string item in inputs.SelectedItems.Cast<string>().ToArray())paths.Remove(item);AddPaths(new string[0]);}};
        Title(box,"解析引擎",18,169,88,34,9.5f,ink,true);
        engine=Add(box,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},108,174,262,30);
        engine.Items.AddRange(new string[]{"本地基础版（离线）","智能选择 · 自动质检"});
        foreach(string name in engineLabels)engine.Items.Add(name+"  ·  待检查");
        Title(box,"基础版 OCR",412,169,116,34,9.5f,ink,true);
        ocr=Add(box,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},534,174,219,30);
        ocr.Items.AddRange(new[]{"自动识别扫描页","每页强制识别","关闭文字识别"});ocr.SelectedIndex=0;
        info=Title(box,"",19,207,734,33,9,muted);
        reuse=Add(box,new CheckBox{Text="复用已验证的结果",Checked=true},20,236,216,28);
        cpu=Add(box,new CheckBox{Text="仅使用 CPU"},266,236,162,28);
        download=Add(box,new CheckBox{Text="允许下载缺失模型（默认关闭）"},462,236,290,28);
        Title(box,"并行解析",18,268,88,30,9.5f,ink,true);
        parallel=Add(box,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},108,270,150,30);
        parallel.Items.AddRange(new[]{"自动（3 个文件）","1 个文件","2 个文件","3 个文件","4 个文件","6 个文件","8 个文件"});
        parallel.SelectedIndex=0;
        Title(box,"同时解析多个文件；Docling / MinerU 的并发受显存与内存限制",266,268,486,30,9,muted);
        engine.SelectedIndexChanged+=(s,e)=>Explain();engine.SelectedIndex=1;
        Title(box,"输出位置",18,306,87,35,9.5f,ink,true);
        destination=Add(box,new TextBox{Text=Path.Combine(root,"结果")},108,311,549,30);
        Btn(box,"更改",670,306,84,()=>PickFolder(true));
        status=Title(this,"准备就绪",25,448,760,37,10,ink,true);
        bar=Add(this,new ProgressBar{Maximum=100,Style=ProgressBarStyle.Continuous},25,489,770,8);
        filePanel=Add(this,new Panel{BackColor=Color.FromArgb(243,247,249)},25,503,770,75);
        log=Add(this,new TextBox{ReadOnly=true,Multiline=true,BackColor=Color.White,ForeColor=muted,ScrollBars=ScrollBars.Vertical,
            BorderStyle=BorderStyle.FixedSingle,Text="每批单独保存，源文件保持不变。解析完成后可浏览、搜索预览并查看失败原因。"},25,586,770,117);
        log.TabStop=false;
        open=Btn(this,"打开输出目录",25,715,146,()=>OpenFile(output));open.Enabled=false;
        preview=Btn(this,"浏览结果",181,715,121,()=>OpenFile(Path.Combine(output,"浏览结果.html")));preview.Enabled=false;
        run=Btn(this,"开始解析",619,715,176,StartJob,true);
        parallel.SelectedIndexChanged+=(s,e)=>SetRows(Workers());
        SetRows(Workers());
        DragEnter+=(s,e)=>{if(worker==null&&e.Data.GetDataPresent(DataFormats.FileDrop))e.Effect=DragDropEffects.Copy;};
        DragDrop+=(s,e)=>{if(worker==null)AddPaths((string[])e.Data.GetData(DataFormats.FileDrop));};
        FormClosing+=(s,e)=>{if(worker!=null){e.Cancel=true;MessageBox.Show("正在解析，请先点击停止，等待结果保存完成。");}};
        if(args.Length==3&&args[0]=="--smoke"){
            test=args[2];destination.Text=test;AddPaths(new[]{args[1]});Shown+=(s,e)=>{Hide();StartJob();};
        }else {AddPaths(args);Shown+=(s,e)=>RefreshEngines();}
    }
    void StartJob(){
        if(worker!=null){
            try{File.WriteAllText(stop,"stop");run.Enabled=false;status.Text="正在停止并保存已完成的结果…";}
            catch(Exception ex){MessageBox.Show(ex.Message);}
            return;
        }
        if(paths.Count==0||String.IsNullOrWhiteSpace(destination.Text)){MessageBox.Show("请先选择文档和输出目录。");return;}
        try{
            string dir=Path.GetFullPath(destination.Text.Trim().Trim('"'));Directory.CreateDirectory(dir);
            string work=Path.Combine(root,".jobs");Directory.CreateDirectory(work);
            job=Path.Combine(work,Guid.NewGuid().ToString("N")+".json");stop=job+".stop";
            File.WriteAllText(job,json.Serialize(new{inputs=paths,destination=dir,engine=engines[engine.SelectedIndex],ocr=new[]{"auto","always","off"}[ocr.SelectedIndex],stop=stop,
                reuse=reuse.Checked,offline=!(download.Enabled&&download.Checked),device=cpu.Checked&&cpu.Enabled?"cpu":"auto",workers=Workers()}),new UTF8Encoding(false));
            complete=false;failed=false;errors.Clear();bar.Value=0;HideRows();log.Clear();status.Text="正在查找文档…";run.Text="停止解析";
            Controls.Find("tools",true)[0].Enabled=false;box.Enabled=open.Enabled=preview.Enabled=false;
            var psi=new ProcessStartInfo(Python(),Args("parse")+" --job \""+job+"\""){
                WorkingDirectory=root,CreateNoWindow=true,UseShellExecute=false,RedirectStandardOutput=true,
                RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8};
            psi.EnvironmentVariables["PYTHONUTF8"]="1";
            worker=new Process{StartInfo=psi};
            worker.OutputDataReceived+=(s,e)=>{if(e.Data!=null)BeginInvoke(new Action(()=>Receive(e.Data)));};
            worker.ErrorDataReceived+=(s,e)=>{if(e.Data!=null)lock(errors)if(errors.Length<5000)errors.AppendLine(e.Data);};
            worker.Start();worker.BeginOutputReadLine();worker.BeginErrorReadLine();
            System.Threading.ThreadPool.QueueUserWorkItem(delegate{worker.WaitForExit();BeginInvoke(new Action(Finish));});
        }catch(Exception ex){failed=true;log.Text=ex.Message;Finish();}
    }
    void Receive(string line){
        try{
            var m=json.Deserialize<Dictionary<string,object>>(line);
            string ev=(string)m["event"];
            if(ev=="progress"||ev=="file"){
                int n=(int)m["done"],total=(int)m["total"];bar.Value=total>0?Math.Max(0,Math.Min(100,(int)(100.0*n/total))):0;
                ShowActive(m);
                if(ev=="progress"){
                    var list=AsList(m["active"]);int running=list==null?0:list.Count;
                    status.Text=String.Format("正在解析   已完成 {0} / {1}    并行 {2} 个文件",n,total,Math.Min(running,rows.Count));
                }else log.AppendText(m["status"]+"   "+m["name"]+"    "+m["chars"]+" 字符   "+m["detail"]+"\r\n");
            }else if(ev=="done"){
                var c=(Dictionary<string,object>)m["counts"];
                output=(string)m["output"];complete=true;
                bool cancelled=(bool)m["cancelled"];
                if(!cancelled)bar.Value=100;
                HideRows();
                status.Text=(cancelled?"已停止":"解析完成")+"     成功 "+c["ok"]+"      需复核 "+c["warning"]+"      失败 "+c["failed"]+"      跳过 "+c["skipped"]+"      扫描提示 "+m["issues"];
                log.AppendText("\r\n复用 "+m["reused"]+" 份     多引擎重试 "+m["retried"]+" 份\r\n保存至   "+output+"\r\n");
            }else if(ev=="error"){log.AppendText((string)m["detail"]+"\r\n");failed=true;}
        }catch(Exception ex){log.AppendText(ex.Message+"\r\n");}
    }
    void Finish(){
        if(worker!=null){worker.Dispose();worker=null;}
        if(job!=null){try{File.Delete(job);File.Delete(stop);}catch(IOException){}}
        HideRows();
        if(!complete){status.Text="未完成，请查看下方提示";log.AppendText(errors.ToString());}
        Controls.Find("tools",true)[0].Enabled=true;box.Enabled=run.Enabled=true;open.Enabled=preview.Enabled=complete;run.Text="开始解析";
        if(test==null)RefreshEngines();
        if(test!=null){File.WriteAllText(Path.Combine(test,"smoke.log"),status.Text+"\r\n"+log.Text);Environment.ExitCode=complete&&!failed?0:1;Close();}
    }
    [STAThread] public static void Main(string[] args){
        Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);Application.Run(new Desk(args));
    }
}
